"""Whether the GitHub run that created a gate stack is still going, from the stack's HonuaGateAttempt tag."""
from __future__ import annotations

import re
import subprocess
from typing import Callable

from launch_stack_observations import ObservationError

REPOSITORY = 'honua-io/honua-release'
# <run>, <run>-<attempt> and run-<run>-attempt-<attempt>, as the producers write it.
ATTEMPT_RE = re.compile(r'(?:run-)?(?P<run>\d+)(?:(?:-attempt)?-\d+)?')
# An install beside others of its run has a two-digit part after the run id.
PART_DIGITS = 2
COMPLETED = 'completed'
READ_TIMEOUT_SECONDS = 60


def read_run_status(run_id: str) -> str | None:
    """None when this repository has no such run."""
    try:
        result = subprocess.run(
            ['gh', 'api', f'repos/{REPOSITORY}/actions/runs/{run_id}', '--jq', '.status'],
            capture_output=True, text=True, timeout=READ_TIMEOUT_SECONDS, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ObservationError(f'run {run_id} could not be read from GitHub') from error
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    if 'HTTP 404' in result.stderr:
        return None
    raise ObservationError(f'run {run_id} could not be read from GitHub')


def run_is_in_progress(attempt: str, read: Callable[[str], str | None] = read_run_status) -> bool:
    match = ATTEMPT_RE.fullmatch(attempt)
    if match is None:
        raise ObservationError(f'its HonuaGateAttempt tag {attempt!r} names no run')
    statuses = [status for run_id in (match['run'], match['run'][:-PART_DIGITS]) if run_id
                if (status := read(run_id)) is not None]
    if not statuses:
        raise ObservationError(f'GitHub has no run for its HonuaGateAttempt tag {attempt!r}')
    return any(status != COMPLETED for status in statuses)
