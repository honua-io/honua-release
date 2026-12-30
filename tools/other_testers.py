"""Failures of a candidate's server in workflows that test it but write no receipt, as the release promise lists them.

A run names its server in its title, or in the name of one of its jobs when it learns the server only while it runs. A
release train tests the pins of its own commit. A run that names no server counts for every candidate, unless it started
before the candidate's source commit existed.
"""
from __future__ import annotations

from dataclasses import dataclass
import functools
import re
import subprocess

import yaml

from attempt_rule import OTHER, TRUNK, UNKNOWN, Server, compared, counts_against, digests_in, every_run, gaps, jobs_of, read_attempts
from candidate_lock_file import MANIFEST, LockError, ReleaseRepository
from producer_history import API, REPOSITORY, SERVER_REPOSITORY, Producer, Reader, built_server, server_of
import release_promise_v2 as promise

TRAIN, NIGHTLY = 'release-train.yml', 'nightly-certification.yml'
NAMED_SOURCE = re.compile(r'\bsource ([0-9a-f]{40})\b')


@dataclass(frozen=True)
class Tester:
    """A workflow and those of its jobs that test the server for one row. Without named jobs, all of them do."""
    runs: Producer
    jobs: tuple[str, ...] = ()

    def is_judged(self, job: str) -> bool:
        return not self.jobs or any(job == name or job.startswith((f'{name} / ', f'{name} (')) for name in self.jobs)


def testers_of(producer: Producer, listed: dict) -> list[Tester]:
    return [Tester(Producer(producer.row, other['repo'], other['workflow']), tuple(other.get('jobs', ())))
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


@functools.lru_cache(maxsize=None)
def _source_date(read, source: str | None) -> str:
    """When the source commit came to exist. No run from before that can have tested it."""
    return read(f'{API}/repos/{SERVER_REPOSITORY}/commits/{source}')['commit']['committer']['date'] if source else ''


def _tested(tester: Tester, run: dict, candidate: promise.Candidate, reader: Reader) -> str:
    """How the server of a run compares with the candidate's."""
    own = server_of(candidate)
    if (tester.runs.repo, tester.runs.workflow) == (REPOSITORY, TRAIN):
        found = compared(own, _pinned_server(reader.repository, run['head_sha']))
    else:
        found = compared(own, server_in(str(run.get('display_title')), candidate))
        built = built_server(run)
        found = compared(own, built) if found == UNKNOWN and built else found
    if found == UNKNOWN and run['created_at'] < _source_date(reader.read, candidate.server_sha):
        return OTHER
    if found == UNKNOWN and tester.runs.workflow == NIGHTLY:
        names = ' '.join(str(job.get('name')) for job in jobs_of(f'{tester.runs.run_url(run)}/attempts/{run["run_attempt"]}', reader.read))
        return str(compared(own, server_in(names, candidate)))
    return str(found)


def _failed_attempts(tester: Tester, run: dict, reader: Reader) -> list[dict]:
    """Every attempt, judged by the tester's own jobs, or none when they failed in no attempt."""
    if run.get('conclusion') == 'success' and run.get('run_attempt') == 1:
        return []
    attempts = [attempt | {'conclusion': 'failure' if attempt['unsuccessful'] else 'success'}
                for attempt in read_attempts(run, tester.runs.run_url(run), reader.read, tester.is_judged)]
    return attempts if any(attempt['unsuccessful'] for attempt in attempts) else []


def failures(tester: Tester, reader: Reader, candidate: promise.Candidate) -> dict:
    """The tester's finished `runs` in which its jobs failed on the candidate's server, and the `gaps` in its history."""
    listed = every_run(tester.runs.url, reader.read, _source_date(reader.read, candidate.server_sha))
    own, failed = [], []
    for run in listed[0]:
        if run.get('head_branch') != TRUNK or run.get('status') != 'completed':
            continue
        server = _tested(tester, run, candidate, reader)
        if not counts_against(server):
            continue
        own.append(run['run_number'])
        if attempts := _failed_attempts(tester, run, reader):
            failed.append(run | {'receipt': None, 'server': server, 'attempts': attempts, 'conclusion': attempts[-1]['conclusion']})
    return {'runs': failed, 'gaps': [f'{tester.runs.workflow}: {gap}' for gap in gaps(listed, own)]}
