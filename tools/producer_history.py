"""Every run of a receipt producer that says something about one candidate's server."""
from __future__ import annotations

from dataclasses import dataclass
import functools
import subprocess
from typing import Callable
import urllib.parse

from attempt_rule import (
    ReadJson, SAME, Server, clean_attempt, compared, counts_against, digests_in, every_run, gaps, read_attempts)
from candidate_lock_file import LockError, ReleaseRepository, platform_lock_at
import release_promise_v2 as promise

API = 'https://api.github.com'
REPOSITORY, SERVER_REPOSITORY = 'honua-io/honua-release', 'honua-io/honua-server'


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


def server_of(candidate: promise.Candidate) -> Server:
    return Server(candidate.identities['serverDigest'], candidate.server_sha)


@functools.lru_cache(maxsize=None)
def _locked_at(repository: ReleaseRepository, commit: str) -> tuple[str, Server] | None:
    """The candidate that a commit's pins derive, and its server. Producers run at the commit that locks their candidate."""
    try:
        candidate = promise.Candidate.from_lock(platform_lock_at(repository, commit))
    except (LockError, KeyError, TypeError, ValueError, SystemExit, OSError, subprocess.CalledProcessError):
        return None
    return candidate.id, server_of(candidate)


def built_server(run: dict) -> Server | None:
    """The server that a scheduled run in the server's own repository built from its commit."""
    is_own_build = (run.get('repository') or {}).get('full_name') == SERVER_REPOSITORY and run.get('event') in ('schedule', 'push')
    return Server(None, run['head_sha']) if is_own_build else None


def _named_server(run: dict, candidate: promise.Candidate, repository: ReleaseRepository) -> Server | None:
    """The server of the candidate that a run's title names, or None when it tested none that anybody can name."""
    title = str(run.get('display_title') or '')
    named = digests_in(title)
    if {candidate.id, candidate.identities['serverDigest']} & set(named) \
            or (candidate.server_sha and candidate.server_sha in title.lower()):
        return server_of(candidate)
    if not named:
        return built_server(run)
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
        run['server'] = compared(server_of(candidate), _tested_server(run, candidate, reader.repository))
        if counts_against(run['server']):
            run['attempts'] = [clean_attempt(run)] if _is_clean(run) else read_attempts(run, producer.run_url(run), reader.read)
        described.append(run)
    return described


def history(producer: Producer, reader: Reader, candidate: promise.Candidate) -> dict:
    """The producer's runs, and why results of the candidate's server may be missing from them."""
    listed = every_run(producer.url, reader.read)
    runs = _own_runs(producer, listed[0], reader, candidate)
    own = [run['run_number'] for run in runs if run['server'] == SAME]
    return {'runs': runs, 'gaps': gaps(listed, own)}
