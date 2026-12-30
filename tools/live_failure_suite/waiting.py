"""Clock and bounded waits shared by every step that talks to a live stack."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
import time
from typing import Callable

POLL_SECONDS = 5.0


class StepTimeout(RuntimeError):
    """A bounded step did not reach its goal in time."""


@dataclass(frozen=True)
class Moment:
    """One instant, as a UTC timestamp for evidence and a monotonic reading for durations."""

    utc: str
    monotonic: float


@dataclass(frozen=True)
class Clock:
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    utc_now: Callable[[], dt.datetime] = field(default=lambda: dt.datetime.now(dt.timezone.utc))
    subscribe: Callable[[Callable[[], None]], Callable[[], None]] | None = None

    def moment(self) -> Moment:
        return Moment(self.utc_now().isoformat(timespec="microseconds"), self.monotonic())


@dataclass(frozen=True)
class Deadline:
    """The whole run's end; a step's own limit never reaches past it."""

    clock: Clock
    ends_at: float

    @classmethod
    def after(cls, clock: Clock, seconds: float) -> Deadline:
        return cls(clock, clock.monotonic() + seconds)

    def remaining(self) -> float:
        return self.ends_at - self.clock.monotonic()

    def require_time(self, step: str) -> None:
        if self.remaining() <= 0:
            raise StepTimeout(f"the run's time ended while {step}")

    def wait_until(self, reached: Callable[[], bool], limit: tuple[float, str]) -> None:
        seconds, goal = limit
        step_ends_at = min(self.ends_at, self.clock.monotonic() + seconds)
        while not reached():
            if self.clock.monotonic() >= step_ends_at:
                raise StepTimeout(f"timed out waiting for {goal}")
            self.clock.sleep(POLL_SECONDS)
