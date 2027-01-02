"""Whether the scheduled check of the list of server testers has passed for the release promise that is in use."""
from __future__ import annotations

import datetime as dt
import subprocess

from attempt_rule import TRUNK, ReadJson
from candidate_lock_file import RELEASE_PROMISE, LockError, ReleaseRepository
import release_promise_v2 as promise

WORKFLOW = 'server-testers.yml'
RUNS = f'https://api.github.com/repos/honua-io/honua-release/actions/workflows/{WORKFLOW}/runs?branch={TRUNK}&status=completed&per_page=1'
COUNTS_FOR = dt.timedelta(days=2)


def _is_current(run: dict, contract: bytes, now: dt.datetime) -> bool:
    """The check says something about the list only if it passed lately and read the same list."""
    started = promise.instant(run.get('run_started_at'))
    return (run.get('conclusion') == 'success' and run.get('head_branch') == TRUNK
            and run.get('event') in ('schedule', 'push', 'workflow_dispatch')
            and started is not None and now - COUNTS_FOR <= started <= now
            and ReleaseRepository().file(run['head_sha'], RELEASE_PROMISE) == contract)


def blocking_limits(read: ReadJson, contract: bytes, now: dt.datetime) -> tuple[str, ...]:
    """Nothing when the latest check passed. A check that cannot be read has not passed."""
    try:
        latest = read(RUNS)['workflow_runs'][:1]
        passed = bool(latest) and _is_current(latest[0], contract, now)
    except (OSError, ValueError, KeyError, TypeError, LockError, subprocess.CalledProcessError):
        passed = False
    return () if passed else (promise.UNCHECKED_TESTERS,)
