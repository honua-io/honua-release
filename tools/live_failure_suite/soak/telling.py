"""Faults the product may not repair alone, so that it must tell a person what is wrong."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import Any, ClassVar

from ..case_session import Recovery
from ..change_sets import ChangeSetRunner
from ..injectors import build_update_request
from ..procedures import UPDATED, ChangeSetProcedure, Procedure, check
from .procedures import STOP_REASON

TOLD_LIMIT_SECONDS = 900.0
UPDATE_LIMIT_SECONDS = 1800.0
# An alarm's own name, such as "x-ops-DatabaseStorage", explains nothing to a person who did not write it.
IDENTIFIER_RE = re.compile(r"\S*(?:[a-z][A-Z]|-ops-)\S*")


@dataclass(kw_only=True)
class ToldFault(Procedure):
    """Judged by the time until the ops inbox names the fault's alarm, and by the words it uses."""

    told_after: float = 0.0
    entries: list[dict[str, Any]] = field(default_factory=list)

    @property
    def alarm(self) -> str:
        return self.spec.injection.parameters["alarm"]

    def is_told(self) -> bool:
        if self.session.fault is None:
            raise RuntimeError("nobody can be told of a fault that has not started")
        name = self.harness.stack.installation.resources[self.alarm]
        self.entries = [entry for entry in self.harness.inbox.entries_between(self.session.window())
                        if name in str(entry.get("title"))]
        if self.entries:
            self.told_after = self.harness.clock.monotonic() - self.session.fault.monotonic
        return bool(self.entries)

    def alarm_is_off(self) -> bool:
        return self.alarm not in self.harness.stack.active_alarms()

    def judged_recovery(self, recovery: Recovery) -> tuple[float, dict[str, Any]]:
        return self.told_after, {"judgedFrom": "the fault, until the ops inbox told a person",
                                 "secondsSinceExperimentRequested": recovery.seconds}

    def checks(self) -> dict[str, dict[str, Any]]:
        words = self.spec.injection.parameters["plainWords"]
        said = [IDENTIFIER_RE.sub("", str(entry.get("explanation"))).lower() for entry in self.entries]
        return {"told_in_plain_words": check(
            any(word in text for text in said for word in words),
            f"the ops inbox must explain the cause with one of: {', '.join(words)}")}


@dataclass(kw_only=True)
class AlarmHeld(ToldFault):
    """Holds one alarm in ALARM until a person has been told, in place of a condition AWS offers no fault for.

    It proves the telling, not the condition."""

    def inject(self) -> None:
        self.session.mark_fault()
        self._set_state("ALARM")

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
            "the installer's update script", lambda: self.harness.installer_update(request))
        self.repair.review(update)
        self.repair.execute(update)
