"""What the steady load did and when, so that silence is never taken for health."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..assertions import redact_value

MAX_ERROR_SAMPLES = 10


class LoadKind(str, Enum):
    READ = "read"
    CREATE = "create"
    EDIT = "edit"
    # Noted when the rows of an import have been read back, or when a step on the way there failed.
    IMPORT = "import"


REQUEST_KINDS = (LoadKind.READ, LoadKind.CREATE, LoadKind.EDIT)


@dataclass(frozen=True)
class Attempt:
    kind: LoadKind
    ended_at: float
    succeeded: bool


@dataclass
class LoadTally:
    attempts: list[Attempt] = field(default_factory=list)
    error_samples: list[str] = field(default_factory=list)

    def note_success(self, kind: LoadKind, at: float) -> None:
        self.attempts.append(Attempt(kind, at, succeeded=True))

    def note_failure(self, kind: LoadKind, at: float, error: Exception) -> None:
        self.attempts.append(Attempt(kind, at, succeeded=False))
        sample = str(redact_value(f"{kind.value}: {type(error).__name__}: {error}"))
        if sample not in self.error_samples and len(self.error_samples) < MAX_ERROR_SAMPLES:
            self.error_samples.append(sample)

    def failures_since(self, started: float) -> int:
        return sum(item.ended_at >= started and not item.succeeded for item in self.attempts)

    def successes_since(self, started: float) -> dict[LoadKind, int]:
        return {kind: sum(item.kind is kind and item.succeeded and item.ended_at >= started for item in self.attempts)
                for kind in LoadKind}

    def longest_silence(self, started: float, ended: float) -> float:
        """The longest time in which no request ended, neither well nor badly."""
        ends = [item.ended_at for item in self.attempts
                if item.kind in REQUEST_KINDS and started <= item.ended_at <= ended]
        moments = [started, *ends, ended]
        return max(later - earlier for earlier, later in zip(moments, moments[1:]))

    def to_dict(self) -> dict[str, Any]:
        succeeded = self.successes_since(float("-inf"))
        return {"attempts": len(self.attempts), "failed": self.failures_since(float("-inf")),
                "succeeded": {kind.value: count for kind, count in succeeded.items()}, "errors": self.error_samples}
