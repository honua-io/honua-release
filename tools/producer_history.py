"""Every run of a receipt producer that says something about one candidate's server image."""
from __future__ import annotations

from dataclasses import dataclass
import functools
from pathlib import Path
import subprocess
from typing import Callable
import urllib.parse

import yaml

from attempt_rule import (
    ReadJson, TRUNK, UNKNOWN_IMAGE, clean_attempt, counts_against, digests_in, every_run, gaps, read_attempts)
from candidate_lock_file import MANIFEST, LockError, ReleaseRepository, platform_lock_at
import release_promise_v2 as promise
from rig_fixes import Failure, RigFixes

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
    fixes: RigFixes
    repository: ReleaseRepository = ReleaseRepository()


@functools.lru_cache(maxsize=None)
def _locked_at(repository: ReleaseRepository, commit: str) -> tuple[str, str | None] | None:
    """The candidate that a commit's pins derive, and its server image. Producers run at the commit that locks their candidate."""
    try:
        candidate = promise.Candidate.from_lock(platform_lock_at(repository, commit))
    except (LockError, KeyError, TypeError, ValueError, SystemExit, OSError, subprocess.CalledProcessError):
        return None
    return candidate.id, candidate.identities['serverDigest']


def _pinned_image(repository: ReleaseRepository, commit: str) -> str:
    try:
        return yaml.safe_load(repository.file(commit, MANIFEST))['components']['honua-server']['digest']
    except (LockError, KeyError, TypeError, yaml.YAMLError):
        return UNKNOWN_IMAGE


def _image_of(run: dict, candidate: promise.Candidate, repository: ReleaseRepository) -> str | None:
    """The server image a run tested, `unknown` when it names a candidate nobody can derive, None when it names nothing."""
    image, title = candidate.identities['serverDigest'], str(run.get('display_title') or '')
    observed = ((run.get('receipt') or {}).get('observed') or {}).get('serverDigest')
    if isinstance(observed, str):
        return observed
    named = digests_in(title)
    if {candidate.id, image} & set(named) or (candidate.server_sha and candidate.server_sha in title.lower()):
        return image
    if not named:
        return None
    locked = _locked_at(repository, run['head_sha'])
    return locked[1] or UNKNOWN_IMAGE if locked and locked[0] in named else UNKNOWN_IMAGE


def _is_clean(run: dict) -> bool:
    return run.get('conclusion') == 'success' and run.get('run_attempt') == 1


def _own_runs(producer: Producer, runs: list[dict], reader: Reader, candidate: promise.Candidate) -> list[dict]:
    described = []
    for run in runs:
        receipt = reader.receipt(producer, run['id']) if digests_in(run.get('display_title')) else None
        run = run | {'receipt': receipt}
        run['server_digest'] = _image_of(run, candidate, reader.repository)
        if counts_against(candidate.identities['serverDigest'], run['server_digest']):
            run['attempts'] = [clean_attempt(run)] if _is_clean(run) else read_attempts(run, producer.run_url(run), reader.read)
        described.append(run)
    return described


def _with_rig_fixes(producer: Producer, runs: list[dict], reader: Reader) -> list[dict]:
    """The runs, with the fault of each attempt whose cause was gate code that a later commit fixed."""
    if producer.repo != REPOSITORY:
        return runs
    judged = [run for run in runs if 'attempts' in run]
    for run in judged:
        repeated = [other['head_sha'] for other in judged if other['run_number'] > run['run_number']]
        for attempt in run['attempts']:
            failure = Failure(producer.row, attempt['run'], run['head_sha'], f'.github/workflows/{producer.workflow}')
            attempt['fault'] = attempt['fault'] or reader.fixes.fault(failure, repeated)
    return runs


def producer_runs(producer: Producer, reader: Reader, candidate: promise.Candidate) -> dict:
    """The producer's runs, and why results of the candidate's image may be missing from them."""
    listed = every_run(producer.url, reader.read)
    runs = _own_runs(producer, listed[0], reader, candidate)
    own = [run['run_number'] for run in runs if run['server_digest'] == candidate.identities['serverDigest']]
    return {'runs': _with_rig_fixes(producer, runs, reader), 'gaps': gaps(listed, own)}


def _called_as(workflow: str, root: Path = promise.ROOT) -> str | None:
    """The train's job that calls this workflow."""
    jobs = yaml.safe_load((root / '.github' / 'workflows' / TRAIN).read_text(encoding='utf-8'))['jobs']
    return next((name for name, job in jobs.items() if job.get('uses') == f'./.github/workflows/{workflow}'), None)


def train_failures(producer: Producer, reader: Reader, candidate: promise.Candidate) -> dict:
    """The release-train runs in which this workflow failed on the candidate's image. A train writes no receipt."""
    job = _called_as(producer.workflow) if producer.repo == REPOSITORY else None
    if job is None:
        return {'runs': [], 'gaps': []}
    train = Producer(producer.row, REPOSITORY, TRAIN)
    listed = every_run(train.url, reader.read)
    runs = [run | {'receipt': None, 'server_digest': _pinned_image(reader.repository, run['head_sha'])}
            for run in listed[0] if run.get('head_branch') == TRUNK]
    image = candidate.identities['serverDigest']
    own = [run for run in runs if counts_against(image, run['server_digest'])]
    failed = []
    for run in own:
        attempts = [] if _is_clean(run) else read_attempts(run, train.run_url(run), reader.read)
        failed += [run | {'attempts': attempts}] if any(_failed_in(job, attempt) for attempt in attempts) else []
    return {'runs': _with_rig_fixes(producer, failed, reader),
            'gaps': [f'{TRAIN}: {gap}' for gap in gaps(listed, [run['run_number'] for run in own])]}


def _failed_in(job: str, attempt: dict) -> bool:
    return any(name.startswith(f'{job} / ') for name in attempt['unsuccessful'])


def history(producer: Producer, reader: Reader, candidate: promise.Candidate) -> dict:
    """The producer's own runs and the trains that called it, with every reason why one may be missing."""
    own, called = producer_runs(producer, reader, candidate), train_failures(producer, reader, candidate)
    return {'runs': own['runs'] + called['runs'], 'gaps': own['gaps'] + called['gaps']}
