"""From when a recovery is judged after an experiment stopped a task: AWS needs time of its own to get there."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
from typing import Any

from .case_session import Recovery
from .gate_stack import as_utc
from .waiting import Moment

FROM_REQUEST = "the request for the experiment"
ACTION_END = "the end of the action that stopped the task"
STOP_SEEN_BY_ECS = "the moment ECS began to stop the killed task"


@dataclass(frozen=True)
class TaskStop:
    """When the task was lost, as AWS reports it, and what that time is."""

    at: Any
    what: str


@dataclass(frozen=True)
class RecoveryClock:
    judged_seconds: float
    judged_from: str
    since_requested: float
    since_task_stopped: float | None = None


def task_stop_clock(recovery: Recovery, first_failure: Moment | None, stop: TaskStop) -> RecoveryClock:
    """Judge from the stop, unless that is unusable or an outage was already under way."""
    stopped = readable_time(stop.at)
    problem = _stop_time_problem(recovery, stopped)
    if stopped is None or problem:
        return RecoveryClock(recovery.seconds, f"{FROM_REQUEST}, because {stop.what} {problem}", recovery.seconds)
    since_stop = (as_utc(recovery.recovered.utc) - stopped).total_seconds()
    if first_failure is not None and as_utc(first_failure.utc) < stopped:
        since_failure = recovery.recovered.monotonic - first_failure.monotonic
        return RecoveryClock(since_failure, f"the first failed write, which came before {stop.what}", recovery.seconds, since_stop)
    return RecoveryClock(since_stop, stop.what, recovery.seconds, since_stop)


def readable_time(value: Any) -> dt.datetime | None:
    try:
        moment = as_utc(value)
    except (AttributeError, OSError, OverflowError, TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def _stop_time_problem(recovery: Recovery, stopped: dt.datetime | None) -> str:
    if stopped is None:
        return "has no readable time"
    if stopped < as_utc(recovery.fault.utc):
        return "came before the request"
    if stopped >= as_utc(recovery.recovered.utc):
        return "came after the observed recovery"
    return ""
