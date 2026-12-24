"""From when a recovery is judged after an experiment stopped a task: AWS needs time of its own to get there."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
from typing import Any

from .case_session import Recovery
from .gate_stack import as_utc
from .waiting import Moment

FROM_REQUEST = "the request for the experiment"
FROM_TASK_STOP = "the end of the action that stopped the task"
FROM_FIRST_FAILURE = "the first failed write, which came before the end of the action that stopped the task"


@dataclass(frozen=True)
class RecoveryClock:
    judged_seconds: float
    judged_from: str
    since_requested: float
    since_task_stopped: float | None = None


def task_stop_clock(recovery: Recovery, first_failure: Moment | None, action_ended_at: Any) -> RecoveryClock:
    """Judge from the end of the action, unless that is unusable or an outage was already under way."""
    ended = _readable_time(action_ended_at)
    problem = _end_time_problem(recovery, ended)
    if ended is None or problem:
        return RecoveryClock(recovery.seconds, f"{FROM_REQUEST}, because the action {problem}", recovery.seconds)
    since_stop = (as_utc(recovery.recovered.utc) - ended).total_seconds()
    if first_failure is not None and as_utc(first_failure.utc) < ended:
        since_failure = recovery.recovered.monotonic - first_failure.monotonic
        return RecoveryClock(since_failure, FROM_FIRST_FAILURE, recovery.seconds, since_stop)
    return RecoveryClock(since_stop, FROM_TASK_STOP, recovery.seconds, since_stop)


def _readable_time(value: Any) -> dt.datetime | None:
    try:
        moment = as_utc(value)
    except (AttributeError, OSError, OverflowError, TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def _end_time_problem(recovery: Recovery, ended: dt.datetime | None) -> str:
    if ended is None:
        return "has no readable end time"
    if ended < as_utc(recovery.fault.utc):
        return "ended before the request"
    if ended >= as_utc(recovery.recovered.utc):
        return "ended after the observed recovery"
    return ""
