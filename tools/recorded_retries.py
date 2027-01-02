"""Repeats a call that was refused for now, and keeps on record that it did: a retry nobody sees hides a flake."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path

from live_failure_suite.waiting import Clock, Deadline


class PassingRefusal(RuntimeError):
    """A call was not taken now and may be taken later."""

    def __init__(self, step: str, reason: str) -> None:
        super().__init__(f'{step}: {reason}')
        self.reason = reason


@dataclass(frozen=True)
class Patience:
    clock: Clock
    seconds: float
    pause_seconds: float


@dataclass
class Tries:
    """Every try of one call."""
    what: str
    tries: int = 0
    seconds: float = 0.0
    refusals: list[str] = field(default_factory=list)
    succeeded: bool = False

    def __str__(self) -> str:
        outcome = 'worked' if self.succeeded else 'failed'
        refused = f"; refused: {', '.join(self.refusals)}" if self.refusals else ''
        return f'{self.what} {outcome} after {self.seconds:.0f} seconds, tries: {self.tries}{refused}'

    def make(self, call: Callable[[], None], patience: Patience) -> None:
        """No try starts after the patience ends."""
        deadline = Deadline.after(patience.clock, patience.seconds)
        try:
            self._repeat(call, patience, deadline)
            self.succeeded = True
        finally:
            self.seconds = round(patience.seconds - deadline.remaining(), 1)

    def _repeat(self, call: Callable[[], None], patience: Patience, deadline: Deadline) -> None:
        while True:
            self.tries += 1
            try:
                return call()
            except PassingRefusal as refusal:
                self.refusals.append(refusal.reason)
                if deadline.remaining() <= patience.pause_seconds:
                    raise
            patience.clock.sleep(patience.pause_seconds)

    def report(self, kept: Path | None) -> None:
        """A refusal is a warning also when a later try worked."""
        print(f"{'::warning::' if self.refusals else ''}{self}", flush=True)
        if self.refusals and (summary := os.environ.get('GITHUB_STEP_SUMMARY')):
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write(f'{self}\n\n')
        if kept:
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_text(json.dumps(asdict(self), indent=2) + '\n', encoding='utf-8')
