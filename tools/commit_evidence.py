#!/usr/bin/env python3
"""Answer the release gate cases that honua-server's CI already ran on the candidate's own source commit.

GitHub says which commit a run tested and how each of its jobs ended; the candidate lock says which commit the
candidate image was built from. A case passes only when every full trunk CI run on that commit, in every attempt,
ran and passed the jobs the case names. No such run is `not-run`. Anything else is `failed`.

  GH_TOKEN=... python3 tools/commit_evidence.py --lock candidate-lock/candidate-lock.json --out case-results.json
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
from typing import Callable

import jsonschema

from candidate_lock_file import ROOT, sha256
import rc_gate_window as window
import release_promise_v2 as promise

PRODUCER = 'commit-evidence'
CASE_RESULTS_SCHEMA = 'honua.gate-case-results/v1'
PASSED, FAILED, NOT_RUN = 'passed', 'failed', 'not-run'
SERVER = 'honua-io/honua-server'
FULL_CI, PR_GATE = 'ci.yml', 'pr-gate.yml'
# Each pattern must match at least one job: a renamed or dropped job fails its case instead of leaving it.
# `Test Suite Summary` is the job that compares the shards that ran with the shards that were planned.
CI_CASES = {
    'server-test-shards': (r'Server Tests \((?!\$).+\)', 'Test Suite Summary'),
    'api-surface': (r'\.NET Foundation Tests \(Server\)', r'Server Tests \(STAC and API Governance \d+\)'),
    'authorization-matrix': (r'Server Tests \(Server Features Admin Authorization Matrix\)',
                             r'Server Tests \(Security and Authorization \d+\)'),
    'aot-build': ('AOT Build Verification', r'Store image proofs / Measure postgis \(aot, amd64\)',
                  r'Store image proofs / Measure postgis \(aot, arm64\)'),
    'format-and-protocol-conformance': (
        r'MCP Certification \(rest\)', r'MCP Certification \(grpc-web\)', 'Protocol profiles',
        'GeoParquet interop evidence / .+', 'GeoArrow interop fixture / .+'),
}
PREVIOUS_IMAGE_CASE = 'previous-image-on-new-schema'
PREVIOUS_IMAGE_JOB = r'PR Gate / Previous image compatibility'
PREVIOUS_IMAGE_SCHEMA = ROOT / 'schemas/previous-image-compatibility.v1.schema.json'
JOB_PAGES = 60


@dataclass(frozen=True)
class CommitRun:
    """One workflow run on the candidate commit and every job of every attempt."""
    run: dict
    jobs: list


def _all_jobs(run_id: int, token: str) -> list[dict]:
    jobs: list[dict] = []
    for page in range(1, JOB_PAGES + 1):
        answer = window._get(f'{window.API}/repos/{SERVER}/actions/runs/{run_id}/jobs?filter=all&per_page=50&page={page}',
                             token)
        jobs += answer['jobs']
        if len(jobs) >= answer['total_count']:
            return jobs
        if not answer['jobs']:
            break
    raise ValueError(f'run {run_id} lists only {len(jobs)} of its jobs')


def trusted_runs(workflow: str, commit: str, token: str) -> list[CommitRun]:
    """The workflow's trunk runs on the commit. A branch or pull request can run the same commit with less in it."""
    runs = window.commit_runs(window.ReceiptSource(SERVER, workflow, '', commit=commit), token)
    if runs is None:
        raise ValueError(f'the {workflow} runs on {commit} could not be listed in full')
    return [CommitRun(run, _all_jobs(run['id'], token)) for run in runs
            if run['head_sha'] == commit and promise.is_trusted_trunk_run(run, SERVER, workflow)]


def jobs_problem(tested: CommitRun, patterns: tuple[str, ...]) -> str | None:
    if tested.run.get('status') != 'completed':
        return f'run {tested.run["id"]} has not finished'
    for pattern in patterns:
        found = [job for job in tested.jobs if re.fullmatch(pattern, job['name'])]
        if not found:
            return f'run {tested.run["id"]} ran no job {pattern}'
        for job in found:
            if job.get('conclusion') != 'success':
                return f'run {tested.run["id"]}: {job["name"]} ended {job.get("conclusion")}'
    return None


def _result(case: str, status: str, detail: str, tested: CommitRun | None = None) -> dict:
    return {'id': case, 'status': status, 'detail': detail, 'evidence': tested.run['html_url'] if tested else None}


def ci_case(case: str, full_runs: list[CommitRun]) -> dict:
    if not full_runs:
        return _result(case, NOT_RUN, 'no full CI run on the candidate commit')
    for tested in full_runs:
        if problem := jobs_problem(tested, CI_CASES[case]):
            return _result(case, FAILED, problem, tested)
    return _result(case, PASSED, '', full_runs[0])


def compatibility_problem(receipt: object, lock: dict) -> str | None:
    """Why the receipt does not show the locked previous release working on the candidate's schema."""
    validator = jsonschema.Draft202012Validator(json.loads(PREVIOUS_IMAGE_SCHEMA.read_text(encoding='utf-8')))
    if error := next(iter(sorted(validator.iter_errors(receipt), key=lambda found: found.json_path)), None):
        return f'{error.json_path}: {error.message[:200]}'
    previous, smoke = lock['previousRelease'], receipt['smoke']
    if receipt['candidate'] != lock['components']['honua-server']['sourceRevision']:
        return 'the receipt names another candidate commit'
    if receipt['previous']['image'].partition('@')[2] != previous['serverDigest'] \
            or receipt['previous']['revision'] != previous['serverRevision']:
        return f'the image that ran is not the server of {previous["tag"]}'
    if receipt['journal'] != receipt['journal_after']:
        return 'the previous image changed the migration journal'
    if smoke['count_after'] != smoke['count_before'] + 1:
        return 'the previous image did not add exactly the feature it wrote'
    return None


def previous_image_case(gate_runs: list[CommitRun], lock: dict, read_receipt: Callable[[dict], object]) -> dict:
    tested_here = [tested for tested in gate_runs
                   if any(re.fullmatch(PREVIOUS_IMAGE_JOB, job['name']) for job in tested.jobs)]
    if not tested_here:
        return _result(PREVIOUS_IMAGE_CASE, NOT_RUN, 'no previous-image check ran on the candidate commit')
    for tested in tested_here:
        problem = jobs_problem(tested, (PREVIOUS_IMAGE_JOB,)) or compatibility_problem(read_receipt(tested.run), lock)
        if problem:
            return _result(PREVIOUS_IMAGE_CASE, FAILED, problem, tested)
    return _result(PREVIOUS_IMAGE_CASE, PASSED, '', tested_here[0])


def _compatibility_receipt(run: dict, token: str) -> object:
    artifact = f'pr-gate-previous-image-compat-{run["run_attempt"]}'
    return window._promise_receipt(window.ReceiptSource(SERVER, PR_GATE, 'receipt.json', artifact), run['id'], token)


def collect(lock_bytes: bytes, token: str) -> dict:
    lock = json.loads(lock_bytes)
    commit = lock['components']['honua-server']['sourceRevision']
    full_runs = [tested for tested in trusted_runs(FULL_CI, commit, token)
                 if str(tested.run['display_title']).startswith(promise.FULL_RUN_TITLE)]
    gate_runs = trusted_runs(PR_GATE, commit, token)
    cases = [ci_case(case, full_runs) for case in CI_CASES]
    cases.append(previous_image_case(gate_runs, lock, lambda run: _compatibility_receipt(run, token)))
    return {'schema': CASE_RESULTS_SCHEMA, 'producer': PRODUCER, 'candidateLockSha256': sha256(lock_bytes), 'cases': cases}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--lock', type=Path, required=True, help='the verified candidate-lock.json')
    parser.add_argument('--out', type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        results = collect(arguments.lock.read_bytes(), os.environ['GH_TOKEN'])
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as error:
        print(f'::error::commit evidence: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    arguments.out.write_text(json.dumps(results, indent=2) + '\n', encoding='utf-8')
    for case in results['cases']:
        print(f'{case["id"]}: {case["status"]} {case["detail"]}'.rstrip())
    return 0


if __name__ == '__main__':
    sys.exit(main())
