"""One line of work of the steady load."""

from __future__ import annotations

import threading
from typing import Callable

from ..waiting import Clock

STEP_SECONDS = 1.0


class LoadLane:
    """Takes one step a second on a thread of its own, so that a slow answer here holds up no other lane."""

    def __init__(self, clock: Clock, step: Callable[[], None]) -> None:
        self._clock, self._step = clock, step
        self._next_step_at = clock.monotonic()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._unsubscribe: Callable[[], None] | None = None

    def start(self) -> None:
        if self._clock.subscribe is not None:
            self._unsubscribe = self._clock.subscribe(self._run_due_step)
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._unsubscribe is not None:
            self._unsubscribe()
        if self._thread is not None:
            self._thread.join()

    def _run(self) -> None:
        while not self._stopped.wait(max(self._next_step_at - self._clock.monotonic(), 0)):
            self._run_due_step()

    def _run_due_step(self) -> None:
        """At most one step a call, so that an outage does not end in a burst of requests."""
        now = self._clock.monotonic()
        if now >= self._next_step_at:
            self._next_step_at = max(self._next_step_at + STEP_SECONDS, now)
            self._step()
