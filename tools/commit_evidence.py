#!/usr/bin/env python3
"""Answer the release gate cases that honua-server's CI already ran on the candidate's own source commit.

GitHub says which commit a run tested and how each of its jobs ended; the candidate lock says which commit the
candidate image was built from. A case passes only when every full trunk CI run on that commit, in every attempt,
ran and passed the jobs the case names. No such run is `not-run`. A lock without a previous release makes the
previous-image case `no-earlier-release`. Anything else is `failed`.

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
import run_history

PRODUCER = 'commit-evidence'
CASE_RESULTS_SCHEMA = 'honua.gate-case-results/v1'
PASSED, FAILED, NOT_RUN, NO_EARLIER_RELEASE = 'passed', 'failed', 'not-run', 'no-earlier-release'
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
# honua-server's MCP job succeeds without testing anything when the SDK it checked out has no certification script.
DECIDING_STEPS = {r'MCP Certification \(.+\)': 'Run MCP Certification Tests'}


@dataclass(frozen=True)
class CommitRun:
    """One workflow run on the candidate commit and every job of every attempt."""
    run: dict
    jobs: list


def _jobs(run: dict, token: str) -> list[dict]:
    return run_history.run_jobs(f'{window.API}/repos/{SERVER}/actions/runs/{run["id"]}', lambda url: window._get(url, token))


def trusted_runs(workflow: str, commit: str, token: str) -> list[CommitRun]:
    """The workflow's trunk runs on the commit. A branch or pull request can run the same commit with less in it."""
    runs = window.commit_runs(window.ReceiptSource(SERVER, workflow, '', commit=commit), token)
    if runs is None:
        raise ValueError(f'the {workflow} runs on {commit} could not be listed in full')
    return [CommitRun(run, _jobs(run, token)) for run in runs
            if run['head_sha'] == commit and promise.is_trusted_trunk_run(run, SERVER, workflow)]


def _job_problem(job: dict) -> str | None:
    if job.get('conclusion') != 'success':
        return f'{job["name"]} ended {job.get("conclusion")}'
    for pattern, deciding in DECIDING_STEPS.items():
        if re.fullmatch(pattern, job['name']) and not any(
                step['name'] == deciding and step.get('conclusion') == 'success' for step in job.get('steps') or []):
            return f'{job["name"]} did not run its step "{deciding}"'
    return None


def jobs_problem(tested: CommitRun, patterns: tuple[str, ...]) -> str | None:
    """Every attempt must hold and pass every named job; GitHub lists the jobs a re-run kept under the new attempt too."""
    run = tested.run
    if run.get('status') != 'completed':
        return f'run {run["id"]} has not finished'
    for attempt in range(1, run['run_attempt'] + 1):
        for pattern in patterns:
            found = [job for job in tested.jobs if job['run_attempt'] == attempt and re.fullmatch(pattern, job['name'])]
            if not found:
                return f'run {run["id"]} attempt {attempt} ran no job {pattern}'
            if problem := next(filter(None, map(_job_problem, found)), None):
                return f'run {run["id"]} attempt {attempt}: {problem}'
    return None


def executed_attempts(tested: CommitRun, pattern: str) -> list[int]:
    """The attempts that really ran the job. A job kept by a re-run is listed again with its first start time."""
    first: dict[str, int] = {}
    for job in tested.jobs:
        if re.fullmatch(pattern, job['name']):
            first[job['started_at']] = min(job['run_attempt'], first.get(job['started_at'], job['run_attempt']))
    return sorted(first.values())


def _not_run(case: str, detail: str) -> dict:
    return {'id': case, 'status': NOT_RUN, 'detail': detail, 'evidence': None}


def _judged(case: str, tested: CommitRun, problem: str | None) -> dict:
    return {'id': case, 'status': FAILED if problem else PASSED, 'detail': problem or '', 'evidence': tested.run['html_url'],
            'tested': {'sourceCommit': tested.run['head_sha']}}


def _passed(case: str, tested: CommitRun, patterns: tuple[str, ...]) -> dict:
    """A pass, dated by the first of its jobs. A re-run lists the jobs it kept again with their first start time."""
    started = min(job['started_at'] for job in tested.jobs for pattern in patterns if re.fullmatch(pattern, job['name']))
    return _judged(case, tested, None) | {'observedAt': started}


def _passed(case: str, tested: CommitRun, patterns: tuple[str, ...]) -> dict:
    """A pass, dated by the first of its jobs. A re-run lists the jobs it kept again with their first start time."""
    started = min(job['started_at'] for job in tested.jobs for pattern in patterns if re.fullmatch(pattern, job['name']))
    return _judged(case, tested, None) | {'observedAt': started}


def ci_case(case: str, full_runs: list[CommitRun]) -> dict:
    if not full_runs:
        return _not_run(case, 'no full CI run on the candidate commit')
    for tested in full_runs:
        if problem := jobs_problem(tested, CI_CASES[case]):
            return _judged(case, tested, problem)
    return _passed(case, full_runs[0], CI_CASES[case])


def compatibility_problem(receipt: object, lock: dict) -> str | None:
    """Why the receipt does not show the locked previous release working on the candidate's schema."""
    if receipt is None:
        return 'the run holds no readable receipt; it may have expired'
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


def previous_image_case(gate_runs: list[CommitRun], lock: dict, read_receipt: Callable[[dict, int], object]) -> dict:
    if lock['previousRelease'] is None:
        return {'id': PREVIOUS_IMAGE_CASE, 'status': NO_EARLIER_RELEASE, 'evidence': None,
                'detail': 'the candidate lock names no earlier release with a supported upgrade to this one'}
    tested_here = [tested for tested in gate_runs
                   if any(re.fullmatch(PREVIOUS_IMAGE_JOB, job['name']) for job in tested.jobs)]
    if not tested_here:
        return _not_run(PREVIOUS_IMAGE_CASE, 'no previous-image check ran on the candidate commit')
    for tested in tested_here:
        problem = jobs_problem(tested, (PREVIOUS_IMAGE_JOB,)) or next(filter(None, (
            compatibility_problem(read_receipt(tested.run, attempt), lock)
            for attempt in executed_attempts(tested, PREVIOUS_IMAGE_JOB))), None)
        if problem:
            return _judged(PREVIOUS_IMAGE_CASE, tested, problem)
    return _passed(PREVIOUS_IMAGE_CASE, tested_here[0], (PREVIOUS_IMAGE_JOB,))


def _compatibility_receipt(run: dict, attempt: int, token: str) -> object:
    artifact = f'pr-gate-previous-image-compat-{attempt}'
    return window._promise_receipt(window.ReceiptSource(SERVER, PR_GATE, 'receipt.json', artifact), run['id'], token)


def collect(lock_bytes: bytes, token: str) -> dict:
    lock = json.loads(lock_bytes)
    commit = lock['components']['honua-server']['sourceRevision']
    full_runs = [tested for tested in trusted_runs(FULL_CI, commit, token)
                 if str(tested.run['display_title']).startswith(promise.FULL_RUN_TITLE)]
    gate_runs = trusted_runs(PR_GATE, commit, token)
    cases = [ci_case(case, full_runs) for case in CI_CASES]
    cases.append(previous_image_case(gate_runs, lock, lambda run, attempt: _compatibility_receipt(run, attempt, token)))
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
