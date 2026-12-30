"""Faults the product may not repair alone, so that it must tell a person what is wrong."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import Any, ClassVar

from ..aws_calls import INSTALLER_UPDATE_SCRIPT
from ..case_session import Recovery
from ..change_sets import ChangeSetRunner
from ..injectors import build_update_request
from ..procedures import UPDATED, ChangeSetProcedure, Procedure, check
from .procedures import STOP_REASON

TOLD_LIMIT_SECONDS = 900.0
UPDATE_LIMIT_SECONDS = 1800.0
# An alarm's own name, such as "x-ops-DatabaseStorage", explains nothing to a person who did not write it.
IDENTIFIER_RE = re.compile(r"\S*(?:[a-z][A-Z]|-ops-)\S*")


@dataclass(frozen=True)
class PlainCause:
    """What an entry must say to name this very fault, and what would name another one just as well."""

    # One word of each group.
    says: tuple[tuple[str, ...], ...]
    never: tuple[str, ...] = ()

    def is_named_by(self, explanation: str) -> bool:
        text = IDENTIFIER_RE.sub("", explanation).lower()
        return all(_says_one_of(group, text) for group in self.says) and not _says_one_of(self.never, text)

    def __str__(self) -> str:
        wanted = " and ".join(f"one of ({', '.join(group)})" for group in self.says)
        return wanted + (f" and none of ({', '.join(self.never)})" if self.never else "")


def _says_one_of(words: tuple[str, ...], text: str) -> bool:
    """Whole words only: "follow the runbook" does not say that something is low."""
    return any(re.search(rf"\b{re.escape(word)}\b", text) for word in words)


@dataclass(kw_only=True)
class ToldFault(Procedure):
    """Judged by the time until the ops inbox names the fault's alarm, and by the words it uses."""

    told_after: float = 0.0
    entries: list[dict[str, Any]] = field(default_factory=list)

    @property
    def alarm(self) -> str:
        return self.spec.injection.parameters["alarm"]

    def prepare(self) -> None:
        """An entry that is open already could be taken for the news of this fault."""
        super().prepare()
        if any(self._is_about_alarm(entry) for entry in self.harness.inbox.open_entries):
            raise RuntimeError(f"the ops inbox already has an entry about {self.alarm}, so another would prove nothing")

    def is_told(self) -> bool:
        if self.session.fault is None:
            raise RuntimeError("nobody can be told of a fault that has not started")
        self.entries = [entry for entry in self.harness.inbox.entries_between(self.session.window())
                        if self._is_about_alarm(entry)]
        if self.entries:
            self.told_after = self.harness.clock.monotonic() - self.session.fault.monotonic
        return bool(self.entries)

    def alarm_is_off(self) -> bool:
        return self.alarm not in self.harness.stack.active_alarms()

    def judged_recovery(self, recovery: Recovery) -> tuple[float, dict[str, Any]]:
        return self.told_after, {"judgedFrom": "the fault, until the ops inbox told a person",
                                 "secondsSinceExperimentRequested": recovery.seconds}

    def checks(self) -> dict[str, dict[str, Any]]:
        cause: PlainCause = self.spec.injection.parameters["cause"]
        said = [str(entry.get("explanation")) for entry in self.entries]
        return {"told_in_plain_words": check(
            any(map(cause.is_named_by, said)), f"the ops inbox must explain the cause with {cause}")}

    def _is_about_alarm(self, entry: dict[str, Any]) -> bool:
        return self.harness.stack.installation.resources[self.alarm] in str(entry.get("title"))


@dataclass(kw_only=True)
class AlarmHeld(ToldFault):
    """Holds one alarm in ALARM until a person has been told, in place of a condition AWS offers no fault for.

    It proves the telling, not the condition."""

    def inject(self) -> None:
        self.session.start_fault(lambda: self._set_state("ALARM"))

    def confirm_fault(self) -> None:
        """The alarm's next evaluation would clear it, so it is raised again until the entry is there."""
        def told_or_raised_again() -> bool:
            told = self.is_told()
            if not told and self.alarm_is_off():
                self._set_state("ALARM")
            return told

        try:
            self.session.watch_until(told_or_raised_again,
                                     (TOLD_LIMIT_SECONDS, f"an ops inbox entry about {self.alarm}"))
        finally:
            # Raising the alarm again is part of the fault, not an operator's help.
            self.session.injected = self.harness.clock.moment()

    def restored(self) -> bool:
        return self.alarm_is_off() and not self.harness.stack.health_problems()

    def clean_up(self) -> None:
        if self.session.fault is not None and not self.alarm_is_off():
            self._set_state("OK")

    def _set_state(self, state: str) -> None:
        self.harness.aws(
            "cloudwatch", "set-alarm-state", "--alarm-name", self.harness.stack.installation.resources[self.alarm],
            "--state-value", state, "--state-reason", STOP_REASON)


@dataclass(kw_only=True)
class WatchdogStopped(ToldFault, ChangeSetProcedure):
    """Nothing watches the watchdog but its missing heartbeat, and only a person can start it again: here, the soak."""

    # Two updates, each with the installer's monitoring time.
    minimum_seconds: ClassVar[float] = 3000.0
    fault_before: str = ""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.repair = ChangeSetRunner(self.harness.aws, self.harness.stack, self.harness.deadline)

    def prepare(self) -> None:
        key = self.spec.injection.parameters["parameterKey"]
        [self.fault_before] = [str(item.get("ParameterValue") or "") for item in self.harness.stack.parameters()
                               if item["ParameterKey"] == key]
        super().prepare()

    def confirm_fault(self) -> None:
        self.session.watch_until(self.is_told, (TOLD_LIMIT_SECONDS, f"an ops inbox entry about {self.alarm}"))
        self.session.watch_until(self._is_stopped, (UPDATE_LIMIT_SECONDS, "the update that stops the watchdog to end"))
        self._start_watchdog()
        self.session.injected = self.harness.clock.moment()

    def restored(self) -> bool:
        return self.repair.ended_as(UPDATED) and self.alarm_is_off() and not self.harness.stack.health_problems()

    def clean_up(self) -> None:
        """The watchdog is started again also when nobody was told, because later faults rely on it."""
        super().clean_up()
        self.repair.discard_unexecuted()
        if self.changes.executed is None or self.repair.executed is not None:
            return
        self.harness.deadline.wait_until(self._is_stopped, (UPDATE_LIMIT_SECONDS, "the watchdog's update to end"))
        self._start_watchdog()
        self.harness.deadline.wait_until(self.restored, (UPDATE_LIMIT_SECONDS, "the watchdog to run again"))

    def _is_stopped(self) -> bool:
        return self.changes.ended_as(UPDATED)

    def _start_watchdog(self) -> None:
        injection = self.spec.injection
        undo = replace(self.spec, injection=replace(
            injection, parameters={**injection.parameters, "parameterValue": self.fault_before}))
        request = build_update_request(undo, self.context, self.harness.stack.description())
        update = self.harness.aws.noting_refusal(
            INSTALLER_UPDATE_SCRIPT, lambda: self.harness.installer_update(request))
        self.repair.review(update)
        self.repair.execute(update)
