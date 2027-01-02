"""Where the time of a stack update went, from AWS's own records. Only a call AWS refuses changes a verdict."""

from __future__ import annotations

from collections.abc import Iterator
import datetime as dt
from typing import Any, Callable

from .assertions import redact_value
from .gate_stack import GateStack, as_utc
from .waiting import Clock, Moment

SLOWEST_RESOURCES = 10
NESTED_STACK_TYPE = "AWS::CloudFormation::Stack"
IN_PROGRESS_SUFFIX = "_IN_PROGRESS"


class UpdateTimeline:
    """Every part is collected on its own: one that cannot be read says why, and changes nothing else."""

    def __init__(self, stack: GateStack, clock: Clock) -> None:
        self._stack = stack
        self._clock = clock
        self._prior_targets: set[str] | None = None
        self._first_new_task: Moment | None = None
        self._problem = ""

    def note_prior_tasks(self) -> None:
        self._first_new_task = None
        self._guarded(lambda: setattr(self, "_prior_targets", set(self._stack.healthy_targets())))

    def look_for_new_task(self) -> None:
        """The load balancer keeps no history, so the moment is the first look that finds another healthy task."""
        if self._prior_targets is None or self._first_new_task or self._problem:
            return
        self._guarded(self._note_new_task)

    def collect(self, executed: Moment, recovered: Moment | None) -> dict[str, Any]:
        # Imported here because the redaction imports this package.
        from gate_stack_evidence import redacted

        started = as_utc(executed.utc)
        events = {name: _or_reason(lambda stack_id=stack_id: self._stack.stack_events(stack_id, executed.utc))
                  for name, stack_id in (("test stack", self._stack.installation.stack_id),
                                         ("install stack", self._stack.installation.install_id))}
        return redacted({
            "changeSetExecutedAt": executed.utc,
            "stackStatuses": {name: _or_reason(lambda found=found: _stack_statuses(found, started))
                              for name, found in events.items()},
            "slowestResources": _or_reason(lambda: _slowest_resources(events, started)),
            "deployments": _or_reason(lambda: self._deployments(executed)),
            "firstNewHealthyTask": {"notCollected": self._problem} if self._problem
            else _point(self._first_new_task, started),
            "recovered": _point(recovered, started),
        })

    def _note_new_task(self) -> None:
        if set(self._stack.healthy_targets()) - (self._prior_targets or set()):
            self._first_new_task = self._clock.moment()

    def _guarded(self, look: Callable[[], None]) -> None:
        """One failed look ends the looking, so that a call that hangs cannot slow every round of the case."""
        try:
            look()
        except Exception as error:  # noqa: BLE001
            self._problem = _reason(error)

    def _deployments(self, executed: Moment) -> list[dict[str, Any]]:
        started = as_utc(executed.utc)
        return [{
            "status": item.get("status"),
            **{name: _at(item[field], started) for name, field in (
                ("created", "createdAt"), ("started", "startedAt"), ("finished", "finishedAt")) if item.get(field)},
        } for item in self._stack.released_deployments(executed.utc)]


def _reason(error: Exception) -> str:
    return str(redact_value(f"{type(error).__name__}: {error}"))


def _or_reason(read: Callable[[], Any]) -> Any:
    try:
        return read()
    except Exception as error:  # noqa: BLE001
        return {"notCollected": _reason(error)}


def _at(value: str | float, started: dt.datetime) -> dict[str, Any]:
    moment = as_utc(value)
    return {"at": moment.isoformat(), "secondsSinceExecuted": round((moment - started).total_seconds(), 1)}


def _point(moment: Moment | None, started: dt.datetime) -> dict[str, Any] | None:
    return _at(moment.utc, started) if moment else None


def _is_the_stack_itself(event: dict[str, Any]) -> bool:
    return event.get("PhysicalResourceId") == event["StackId"]


def _stack_statuses(events: Any, started: dt.datetime) -> Any:
    if not isinstance(events, list):
        return events
    return [{"status": item["ResourceStatus"], **_at(item["Timestamp"], started)}
            for item in reversed(events) if _is_the_stack_itself(item)]


def _slowest_resources(events: dict[str, Any], started: dt.datetime) -> list[dict[str, Any]]:
    """The longest single changes of a resource; an update and its undoing are two.

    The nested stack is left out, because its own resources are here.
    """
    changes = [change for stack, found in events.items() if isinstance(found, list)
               for change in _resource_changes(stack, found, started)]
    return sorted(changes, key=lambda change: change["seconds"], reverse=True)[:SLOWEST_RESOURCES]


def _resource_changes(stack: str, events: list[dict[str, Any]], started: dt.datetime) -> Iterator[dict[str, Any]]:
    begun: dict[str, dict[str, Any]] = {}
    for item in reversed(events):
        name = item["LogicalResourceId"]
        if item.get("ResourceType") == NESTED_STACK_TYPE:
            continue
        if item["ResourceStatus"].endswith(IN_PROGRESS_SUFFIX):
            begun.setdefault(name, item)
        elif name in begun:
            yield _change(stack, (begun.pop(name), item), started)
    for item in begun.values():
        yield _change(stack, (item, events[0]), started)


def _change(stack: str, ends: tuple[dict[str, Any], dict[str, Any]], started: dt.datetime) -> dict[str, Any]:
    """The time a resource took; one that never ended lasts until the stack's last event and keeps its status."""
    first, last = ends
    ended = last["LogicalResourceId"] == first["LogicalResourceId"]
    seconds = (as_utc(last["Timestamp"]) - as_utc(first["Timestamp"])).total_seconds()
    return {"resource": first["LogicalResourceId"], "type": first.get("ResourceType"), "stack": stack,
            "status": (last if ended else first)["ResourceStatus"], "seconds": round(seconds, 1),
            "started": _at(first["Timestamp"], started)}
