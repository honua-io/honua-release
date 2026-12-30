"""When each phase of a case started and how long it took, also in a case that failed half-way."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .waiting import Clock, Moment

AWAITING_HEALTH = "waiting for health"
PREPARING = "preparing"
INJECTING = "injecting"
CONFIRMING_FAULT = "confirming the fault"
RECOVERING = "recovering"
GATHERING_EVIDENCE = "gathering evidence"
AWAITING_IMPORTS = "gathering evidence: remaining imports"
AWAITING_SCALE_IN = "gathering evidence: scaling in"
PUBLISHING = "gathering evidence: publishing"
COUNTING_ROWS = "gathering evidence: counting rows"
WATCHING_INBOX = "watching the inbox"
CHECKING_OUTCOME = "checking the outcome"
COLLECTING_CAUSE = "collecting the cause evidence"
CLEANING_UP = "cleaning up"


@dataclass
class PhaseLog:
    """A case is in exactly one phase at a time, so the durations add up to the whole case."""

    clock: Clock
    report: Callable[[str], None] = lambda _phase: None
    attempt: int = 1
    ended: list[dict[str, Any]] = field(default_factory=list)
    _current: tuple[int, str, Moment] | None = None

    def enter(self, phase: str) -> None:
        self.end()
        self._current = (self.attempt, phase, self.clock.moment())
        self.report(phase)

    def end(self) -> None:
        if self._current is None:
            return
        attempt, phase, started = self._current
        self.ended.append({"attempt": attempt, "phase": phase, "startedAt": started.utc,
                           "seconds": round(self.clock.monotonic() - started.monotonic, 1)})
        self._current = None


def phase_table(phases_by_case: Iterable[tuple[str, tuple[dict[str, Any], ...]]]) -> list[str]:
    rows = [f"| `{case_id}` | {item['attempt']} | {item['phase']} | {item['startedAt']} | {item['seconds']} |"
            for case_id, phases in phases_by_case for item in phases]
    return ["", "| Case | Attempt | Phase | Started | Duration (s) |", "| --- | --- | --- | --- | --- |", *rows] if rows else []
