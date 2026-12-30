"""The accepted security findings that a passing image scan row hides.

`gate-security.yml` leaves the findings in the ledger out of its repository scan. The scanner also obeys a plain ignore
file and ignore comments in the scanned files. What counts is what the commit held that each scan ran at."""
from __future__ import annotations

import subprocess

import yaml

from candidate_lock_file import LockError, ReleaseRepository
import release_promise_v2 as promise

LEDGER, PLAIN_LIST = '.trivyignore.yaml', '.trivyignore'
INLINE = '(trivy|tfsec):ignore'
NO_MATCH = 1
ROW, WORKFLOW = 'supply', 'gate-security.yml'


def _in_ledger(repository: ReleaseRepository, commit: str) -> int:
    ledger = yaml.safe_load(repository.file(commit, LEDGER)) or {}
    return sum(len(entries or ()) for entries in ledger.values())


def _in_plain_list(repository: ReleaseRepository, commit: str) -> int:
    lines = repository.file(commit, PLAIN_LIST).decode('utf-8').splitlines()
    return sum(bool(line.strip()) and not line.lstrip().startswith('#') for line in lines)


def _in_comments(repository: ReleaseRepository, commit: str) -> int:
    found = subprocess.run(['git', '-C', str(repository.root), 'grep', '-IhE', INLINE, commit], capture_output=True)
    if found.returncode not in (0, NO_MATCH):
        raise LockError(f'the files of {commit} could not be searched for ignore comments')
    return len(found.stdout.splitlines())


def exceptions_at(repository: ReleaseRepository, commit: str) -> int:
    present = repository.git('ls-tree', '--name-only', commit, '--', LEDGER, PLAIN_LIST).decode('utf-8').split()
    listed = {LEDGER: _in_ledger, PLAIN_LIST: _in_plain_list}
    return sum(listed[name](repository, commit) for name in present) + _in_comments(repository, commit)


def _scanned_commits(record: dict, candidate: promise.Candidate) -> set[str]:
    """The commits whose scans can pass the row for this candidate, or the current one before any did."""
    runs = (record.get(WORKFLOW) or {}).get('runs', ())
    return {run['head_sha'] for run in runs if candidate.id in promise.digests_in(run.get('display_title'))} or {'HEAD'}


def blocking_limits(record: dict, candidate: promise.Candidate) -> tuple[str, ...]:
    """What keeps the row from counting while an accepted finding is hidden. A ledger that cannot be read may hide some."""
    repository = ReleaseRepository()
    try:
        used = max(exceptions_at(repository, commit) for commit in _scanned_commits(record, candidate))
    except (OSError, KeyError, TypeError, AttributeError, yaml.YAMLError, LockError):
        return (f'nobody could read how many accepted-risk exceptions were in use when the {ROW} row passed',)
    return (f'accepted-risk exceptions in use: {used}. The security scan of the {ROW} row does not report them',) if used else ()
