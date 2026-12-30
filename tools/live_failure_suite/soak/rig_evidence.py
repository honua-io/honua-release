"""Tells which red reasons of a soak come from a call that AWS refused the suite, by the calls the run recorded."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ..assertions import redact_value
from ..aws_calls import RefusedCall

NO_LASTING_QUIET_KNOWN = "nobody knows whether the install came back to normal: "


@dataclass(frozen=True)
class RigEvidence:
    """Whatever it does not explain word for word is a finding about the server."""

    recorded: Sequence[RefusedCall]

    @property
    def calls(self) -> list[RefusedCall]:
        """Those that the suite made itself: a refused script of the installer says something about the installer."""
        return [call for call in self.recorded if call.is_own]

    def explains(self, text: str) -> bool:
        said = [*self._errors, *(str(redact_value(call.refusal)) for call in self.calls)]
        return self._is_made_of(text.removeprefix(NO_LASTING_QUIET_KNOWN), said)

    def ended(self, problems: Sequence[str]) -> bool:
        """Whether a refused call broke the run off."""
        return any(self._is_made_of(text, self._errors) for text in problems)

    @property
    def _errors(self) -> list[str]:
        return [str(redact_value(call.error)) for call in self.calls]

    @staticmethod
    def _is_made_of(text: str, known: list[str]) -> bool:
        rest = text
        for said in sorted(known, key=len, reverse=True):
            rest = rest.replace(said, "")
        return bool(text) and not rest.strip("; ")
