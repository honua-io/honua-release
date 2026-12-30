"""The accepted security findings that a passing image scan row hides.

`gate-security.yml` leaves the findings in the ledger out of its repository scan, so the scan passes with them. What
counts is the ledger at the commit each scan ran at, not only the one of today."""
from __future__ import annotations

import subprocess

import yaml

from candidate_lock_file import LockError, ReleaseRepository
import release_promise_v2 as promise

LEDGER = '.trivyignore.yaml'
ROW, WORKFLOW = 'supply', 'gate-security.yml'


def exceptions_at(repository: ReleaseRepository, commit: str) -> int:
    if not repository.git('ls-tree', '--name-only', commit, '--', LEDGER).strip():
        return 0
    ledger = yaml.safe_load(repository.file(commit, LEDGER)) or {}
    return sum(len(entries or ()) for entries in ledger.values())


def _scanned_commits(record: dict, candidate: promise.Candidate) -> set[str]:
    """The commits whose scans can pass the row for this candidate, or the current one before any did."""
    runs = (record.get(WORKFLOW) or {}).get('runs', ())
    return {run['head_sha'] for run in runs if candidate.id in promise.digests_in(run.get('display_title'))} or {'HEAD'}


def blocking_limits(record: dict, candidate: promise.Candidate) -> tuple[str, ...]:
    """What keeps the row from counting while an accepted finding is hidden. A ledger that cannot be read may hide some."""
    repository = ReleaseRepository()
    try:
        used = max(exceptions_at(repository, commit) for commit in _scanned_commits(record, candidate))
    except (OSError, KeyError, TypeError, AttributeError, yaml.YAMLError, LockError, subprocess.CalledProcessError):
        return (f'nobody could read how many accepted-risk exceptions {LEDGER} held when the {ROW} row passed',)
    return (f'accepted-risk exceptions in use: {used}. {LEDGER} hides them from the security scan of the {ROW} row',) if used else ()
