"""Failures of a candidate's server in workflows that test it but write no receipt, as the release promise lists them.

A run names its server in its title, or in the name of one of its jobs when it learns the server only while it runs. A
release train tests the pins of its own commit. A run that names no server counts for every candidate, unless its
latest attempt began before the candidate's source commit existed.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from http import HTTPStatus
import re
import subprocess
import urllib.error

import yaml

from attempt_rule import OTHER, SAME, TRUNK, UNKNOWN, Server, compared, counts_against, digests_in, every_run, gaps, jobs_of, read_attempts
from candidate_lock_file import MANIFEST, LockError, ReleaseRepository
from producer_history import (
    API, REPOSITORY, SERVER_REPOSITORY, Producer, Reader, built_server, history_start, is_clean, server_of, source_date)
import release_promise_v2 as promise

TRAIN, NIGHTLY = 'release-train.yml', 'nightly-certification.yml'
CONFORMANCE_ACTION = re.compile(r'honua-io/honua-server/\.github/actions/sdk-conformance@([0-9a-f]{40})')
CONFORMANCE_LOCK = 'tests/sdk-conformance/server.lock.json'
NAMED_SOURCE = re.compile(r'\bsource ([0-9a-f]{40})\b')


@dataclass(frozen=True)
class Tester:
    """A workflow and those of its jobs that test the server for one row. Without named jobs, all of them do."""
    runs: Producer
    jobs: tuple[str, ...] = ()
    server_pins: str = ''
    server_in_jobs: bool = False

    def is_judged(self, job: str) -> bool:
        return not self.jobs or any(job == name or job.startswith((f'{name} / ', f'{name} (')) for name in self.jobs)


def testers_of(producer: Producer, listed: dict) -> list[Tester]:
    return [Tester(Producer(producer.row, other['repo'], other['workflow']), tuple(other.get('jobs', ())),
                   other.get('serverPins', ''), other.get('serverInJobs', other['workflow'] == NIGHTLY))
            for other in listed.get(producer.workflow, ())]


def _pinned_server(repository: ReleaseRepository, commit: str) -> Server:
    try:
        pin = yaml.safe_load(repository.file(commit, MANIFEST))['components']['honua-server']
        return Server(pin['digest'], pin['sha'])
    except (LockError, KeyError, TypeError, yaml.YAMLError, subprocess.CalledProcessError):
        return Server()


def server_in(text: str, candidate: promise.Candidate) -> Server:
    """The server a title or a job name states."""
    own, digests, source = server_of(candidate), digests_in(text), NAMED_SOURCE.search(text.lower())
    if own.digest in digests or candidate.id in digests:
        return own
    return Server(None, source[1] if source else None)


def _names_in_jobs(tester: Tester, run: dict, candidate: promise.Candidate, reader: Reader) -> str:
    """The server that the jobs of a run name. Each attempt may have tested another one, so one that counts is enough."""
    found = set()
    for number in range(1, run['run_attempt'] + 1):
        jobs = jobs_of(f'{tester.runs.run_url(run)}/attempts/{number}', reader.read)
        found.add(compared(server_of(candidate), server_in(' '.join(str(job.get('name')) for job in jobs), candidate)))
    return next(comparison for comparison in (SAME, UNKNOWN, OTHER) if comparison in found)


def _file(reader: Reader, repo: str, path: str, commit: str) -> str:
    return base64.b64decode(reader.read(f'{API}/repos/{repo}/contents/{path}?ref={commit}')['content']).decode()


def _names_pinned(tester: Tester, run: dict, candidate: promise.Candidate, reader: Reader) -> str:
    """The server that the repository of a scheduled or pushed run pins at the commit it ran at, if it pinned one then.

    A pin file that is a workflow leaves the choice to honua-server's conformance action, which has its own lock."""
    try:
        pins, own = _file(reader, tester.runs.repo, tester.server_pins, run['head_sha']), server_of(candidate)
        if tester.server_pins.startswith('.github/workflows/'):
            pins = ' '.join(_file(reader, SERVER_REPOSITORY, CONFORMANCE_LOCK, commit) for commit in CONFORMANCE_ACTION.findall(pins))
    except urllib.error.HTTPError as error:
        if error.code != HTTPStatus.NOT_FOUND:
            raise
        return UNKNOWN
    if not pins:
        return UNKNOWN
    return SAME if any(name and name in pins for name in (own.digest, own.source)) else OTHER


def _tested(tester: Tester, run: dict, candidate: promise.Candidate, reader: Reader) -> str:
    """How the server of a run compares with the candidate's."""
    own = server_of(candidate)
    if (tester.runs.repo, tester.runs.workflow) == (REPOSITORY, TRAIN):
        found = compared(own, _pinned_server(reader.repository, run['head_sha']))
    else:
        found = compared(own, server_in(str(run.get('display_title')), candidate))
        built = None if tester.server_in_jobs else built_server(run)
        found = compared(own, built) if found == UNKNOWN and built else found
    if found != UNKNOWN:
        return str(found)
    if tester.server_in_jobs and (named := _names_in_jobs(tester, run, candidate, reader)) != UNKNOWN:
        return named
    if str(run.get('run_started_at')) < source_date(reader.read, candidate.server_sha):
        return OTHER
    if tester.server_pins and run.get('event') != 'workflow_dispatch':
        return _names_pinned(tester, run, candidate, reader)
    return UNKNOWN


def _failed_attempts(tester: Tester, run: dict, reader: Reader) -> list[dict]:
    """Every attempt, judged by the tester's own jobs, or none when they failed in no attempt. A job that still runs has
    not failed."""
    attempts = read_attempts(run, tester.runs.run_url(run), reader.read, tester.is_judged)
    if run['status'] != 'completed':
        attempts[-1]['unsuccessful'] = attempts[-1]['failed']
    attempts = [attempt | {'conclusion': 'failure' if attempt['unsuccessful'] else 'success'} for attempt in attempts]
    return attempts if any(attempt['unsuccessful'] for attempt in attempts) else []


def _still_runs(run: dict) -> dict:
    return {'run': run['html_url'], 'actor': (run.get('triggering_actor') or {}).get('login'), 'reason': 'it is still running'}


def failures(tester: Tester, reader: Reader, candidate: promise.Candidate) -> dict:
    """The `runs` in which the tester's jobs failed on the candidate's server, those `notCounted`, and the `gaps`."""
    since = history_start(reader.read, candidate.server_sha)
    listed = every_run(tester.runs.url, reader.read, since)
    failed, ignored = [], []
    for run in listed[0]:
        if run.get('event') == 'pull_request' or is_clean(run):
            continue
        server = _tested(tester, run, candidate, reader)
        if not counts_against(server):
            continue
        attempts = _failed_attempts(tester, run, reader)
        if attempts:
            failed.append(run | {'receipt': None, 'server': server, 'attempts': attempts, 'status': 'completed',
                                 'head_branch': TRUNK, 'conclusion': attempts[-1]['conclusion']})
        elif run['status'] != 'completed':
            ignored.append(_still_runs(run))
    return {'runs': failed, 'notCounted': ignored, 'gaps': [f'{tester.runs.workflow}: {gap}' for gap in gaps(listed, since)]}
