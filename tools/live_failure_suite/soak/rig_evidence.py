"""Tells which red reasons of a soak come from a call that AWS refused the suite, by the calls the run recorded."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ..assertions import redact_value
from ..aws_calls import RefusedCall
from ..models import CaseResult
from ..phase_times import RECOVERING

NO_LASTING_QUIET_KNOWN = "nobody knows whether the install came back to normal: "


@dataclass(frozen=True)
class RigEvidence:
    """Whatever it does not explain word for word is a finding about the server, whether it was found before the
    refused call or after it."""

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

    def explains_case(self, result: CaseResult, problems: Sequence[str]) -> bool:
        """An assertion that failed is part of the case's error. One that is missing is explained only when a refused
        call broke the case off, and then only before the install was late."""
        found = [text for text in (result.error, *problems) if text]
        if not found or not all(map(self.explains, found)):
            return False
        is_broken_off = any(error in result.error for error in self._errors)
        return not _is_late(result) if is_broken_off else not result.missing_assertions

    @property
    def _errors(self) -> list[str]:
        return [str(redact_value(call.error)) for call in self.calls]

    @staticmethod
    def _is_made_of(text: str, known: list[str]) -> bool:
        rest = text
        for said in sorted(known, key=len, reverse=True):
            rest = rest.replace(said, "")
        return bool(text) and not rest.strip("; ")


def _is_late(result: CaseResult) -> bool:
    waited = sum(phase["seconds"] for phase in result.phases if phase["phase"] == RECOVERING)
    return waited > result.recovery_limit["seconds"]
