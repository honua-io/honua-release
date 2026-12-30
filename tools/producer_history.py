"""Every run of a receipt producer that says something about one candidate's server."""
from __future__ import annotations

from dataclasses import dataclass
import functools
from pathlib import Path
import subprocess
from typing import Callable
import urllib.parse

import yaml

from attempt_rule import (
    OTHER, ReadJson, SAME, TRUNK, Server, clean_attempt, compared, counts_against, digests_in, every_run, gaps, read_attempts)
from candidate_lock_file import MANIFEST, LockError, ReleaseRepository, platform_lock_at
import release_promise_v2 as promise

API = 'https://api.github.com'
REPOSITORY, TRAIN = 'honua-io/honua-release', 'release-train.yml'


@dataclass(frozen=True)
class Producer:
    """One workflow that writes one row's receipt."""
    row: str
    repo: str
    workflow: str

    @property
    def url(self) -> str:
        return f'{API}/repos/{self.repo}/actions/workflows/{urllib.parse.quote(self.workflow)}'

    def run_url(self, run: dict) -> str:
        return f'{API}/repos/{self.repo}/actions/runs/{run["id"]}'


@dataclass(frozen=True)
class Reader:
    """How GitHub, a run's receipt and this repository's history are read."""
    read: ReadJson
    receipt: Callable[[Producer, int], dict | None]
    repository: ReleaseRepository = ReleaseRepository()


def _server(candidate: promise.Candidate) -> Server:
    return Server(candidate.identities['serverDigest'], candidate.server_sha)


@functools.lru_cache(maxsize=None)
def _locked_at(repository: ReleaseRepository, commit: str) -> tuple[str, Server] | None:
    """The candidate that a commit's pins derive, and its server. Producers run at the commit that locks their candidate."""
    try:
        candidate = promise.Candidate.from_lock(platform_lock_at(repository, commit))
    except (LockError, KeyError, TypeError, ValueError, SystemExit, OSError, subprocess.CalledProcessError):
        return None
    return candidate.id, _server(candidate)


def _pinned_server(repository: ReleaseRepository, commit: str) -> Server:
    try:
        pin = yaml.safe_load(repository.file(commit, MANIFEST))['components']['honua-server']
        return Server(pin['digest'], pin['sha'])
    except (LockError, KeyError, TypeError, yaml.YAMLError):
        return Server()


def _named_server(run: dict, candidate: promise.Candidate, repository: ReleaseRepository) -> Server | None:
    """The server of the candidate that a run's title names, or None when it names none."""
    title = str(run.get('display_title') or '')
    named = digests_in(title)
    if {candidate.id, candidate.identities['serverDigest']} & set(named) \
            or (candidate.server_sha and candidate.server_sha in title.lower()):
        return _server(candidate)
    if not named:
        return None
    locked = _locked_at(repository, run['head_sha'])
    return locked[1] if locked and locked[0] in named else Server()


def _tested_server(run: dict, candidate: promise.Candidate, repository: ReleaseRepository) -> Server | None:
    """The named server, with the image that the run's receipt observed when there is one."""
    named = _named_server(run, candidate, repository)
    observed = ((run.get('receipt') or {}).get('observed') or {}).get('serverDigest')
    return Server(observed, named.source if named else None) if isinstance(observed, str) else named


def _is_clean(run: dict) -> bool:
    return run.get('conclusion') == 'success' and run.get('run_attempt') == 1


def _own_runs(producer: Producer, runs: list[dict], reader: Reader, candidate: promise.Candidate) -> list[dict]:
    described = []
    for run in runs:
        receipt = reader.receipt(producer, run['id']) if digests_in(run.get('display_title')) else None
        run = run | {'receipt': receipt}
        run['server'] = compared(_server(candidate), _tested_server(run, candidate, reader.repository))
        if counts_against(run['server']):
            run['attempts'] = [clean_attempt(run)] if _is_clean(run) else read_attempts(run, producer.run_url(run), reader.read)
        described.append(run)
    return described


def producer_runs(producer: Producer, reader: Reader, candidate: promise.Candidate) -> dict:
    """The producer's runs, and why results of the candidate's server may be missing from them."""
    listed = every_run(producer.url, reader.read)
    runs = _own_runs(producer, listed[0], reader, candidate)
    own = [run['run_number'] for run in runs if run['server'] == SAME]
    return {'runs': runs, 'gaps': gaps(listed, own)}


def _called_as(workflow: str, root: Path = promise.ROOT) -> str | None:
    """The train's job that calls this workflow."""
    jobs = yaml.safe_load((root / '.github' / 'workflows' / TRAIN).read_text(encoding='utf-8'))['jobs']
    return next((name for name, job in jobs.items() if job.get('uses') == f'./.github/workflows/{workflow}'), None)


def train_failures(producer: Producer, reader: Reader, candidate: promise.Candidate) -> dict:
    """The release-train runs in which this workflow failed on the candidate's server. A train writes no receipt."""
    job = _called_as(producer.workflow) if producer.repo == REPOSITORY else None
    if job is None:
        return {'runs': [], 'gaps': []}
    train = Producer(producer.row, REPOSITORY, TRAIN)
    listed = every_run(train.url, reader.read)
    runs = [run | {'receipt': None, 'server': compared(_server(candidate), _pinned_server(reader.repository, run['head_sha']))}
            for run in listed[0] if run.get('head_branch') == TRUNK]
    own = [run for run in runs if run['server'] != OTHER]
    failed = []
    for run in own:
        attempts = [] if _is_clean(run) else read_attempts(run, train.run_url(run), reader.read, lambda name: name.startswith(f'{job} / '))
        failed += [run | {'attempts': attempts}] if any(attempt['unsuccessful'] for attempt in attempts) else []
    return {'runs': failed, 'gaps': [f'{TRAIN}: {gap}' for gap in gaps(listed, [run['run_number'] for run in own])]}


def history(producer: Producer, reader: Reader, candidate: promise.Candidate) -> dict:
    """The producer's own runs and the trains that called it, with every reason why one may be missing."""
    own, called = producer_runs(producer, reader, candidate), train_failures(producer, reader, candidate)
    return {'runs': own['runs'] + called['runs'], 'gaps': own['gaps'] + called['gaps']}
