"""Watches one case from its fault to recovery: probe writes, ops inbox, and time to recover."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Callable

from .assertions import DataProbe, ops_inbox_rules_between
from .aws_calls import RecordedAws
from .gate_stack import GateStack
from .models import CaseSpec, ProbeResult
from .probe_layer import ProbeLayer
from .service_api import ServiceApi, ServiceError
from .waiting import POLL_SECONDS, Clock, Deadline, Moment, StepTimeout

BASELINE_WRITES = 3
STEADY_CHECKS = 3
# Long enough to measure a recovery that misses its limit instead of only reporting a timeout.
RECOVERY_LIMIT_FACTOR = 3
EXPECTED_ENTRY_LIMIT_SECONDS = 600.0
QUIET_INBOX_SECONDS = 180.0
SERVE_ERRORS_FAULT = "ServeErrors"


# One dropped connection is not an outage; two writes in a case are.
DROPPED_WRITES_ALLOWED = 1


@dataclass(frozen=True)
class Harness:
    """What every case works with."""

    aws: RecordedAws
    stack: GateStack
    api: ServiceApi
    layer: ProbeLayer
    deadline: Deadline

    @property
    def clock(self) -> Clock:
        return self.deadline.clock


@dataclass
class ProbeTally:
    """Probe requests sent since the fault, and how many met the injected error."""

    sent: int = 0
    failed: int = 0
    injected_errors: int = 0


@dataclass(frozen=True)
class Recovery:
    fault: Moment
    recovered: Moment

    @property
    def seconds(self) -> float:
        return self.recovered.monotonic - self.fault.monotonic


@dataclass
class CaseSession:
    harness: Harness
    spec: CaseSpec
    probe: DataProbe
    fault: Moment | None = None
    injected: Moment | None = None
    recovery: Recovery | None = None
    tally: ProbeTally = field(default_factory=ProbeTally)
    outage_tally: ProbeTally = field(default_factory=ProbeTally)
    _findings: dict[str, dict[str, Any]] = field(default_factory=dict)

    def write_baseline(self) -> None:
        """Writes that must all succeed before anything is injected."""
        for _ in range(BASELINE_WRITES):
            self.probe.write(self.harness.clock.moment().utc)

    def mark_fault(self) -> None:
        self.fault = self.harness.clock.moment()
        self.tally = ProbeTally()

    def watch(self) -> bool:
        """One round: a probe write and an ops inbox read. Returns whether the write was acknowledged."""
        acknowledged = self._try_write()
        try:
            self._read_inbox()
        except ServiceError:
            # An unreadable inbox is read again next round; the case still ends with a successful read.
            pass
        return acknowledged

    def watch_until(self, reached: Callable[[], bool], limit: tuple[float, str]) -> None:
        def watched() -> bool:
            self.watch()
            return reached()

        self.harness.deadline.wait_until(watched, limit)

    def wait_for_recovery(self, restored: Callable[[], bool]) -> Recovery:
        """Recovery is the first of several consecutive rounds that find the install restored and writable."""
        if self.fault is None:
            raise RuntimeError("recovery cannot be measured before the fault is marked")
        steady: list[Moment] = []

        def recovered() -> bool:
            if self.watch() and restored():
                steady.append(self.harness.clock.moment())
            else:
                steady.clear()
            return len(steady) >= STEADY_CHECKS

        limit = self.spec.pass_rule.max_recovery_seconds * RECOVERY_LIMIT_FACTOR
        self.harness.deadline.wait_until(recovered, (limit, "the install to recover"))
        self.recovery = Recovery(self.fault, steady[0])
        self.outage_tally, self.tally = self.tally, ProbeTally()
        return self.recovery

    def require_lasting_recovery(self) -> None:
        """An install that breaks again while the case watches its inbox has not recovered."""
        problems = self.harness.stack.health_problems()
        if self.tally.failed > DROPPED_WRITES_ALLOWED:
            problems.append(f"{self.tally.failed} of {self.tally.sent} writes failed")
        if problems:
            raise RuntimeError(f"the install broke again after it recovered: {'; '.join(problems)}")

    def settle_inbox(self) -> None:
        """Wait for the entry the case expects, or give an unexpected one time to show."""
        expected = self.spec.pass_rule.expected_ops_inbox_kind
        if expected is None:
            quiet_until = self.harness.clock.monotonic() + QUIET_INBOX_SECONDS
            self.watch_until(lambda: self.harness.clock.monotonic() >= quiet_until,
                             (QUIET_INBOX_SECONDS + POLL_SECONDS, "the ops inbox to stay quiet"))
            return
        try:
            self.watch_until(lambda: expected in self.inbox_rules(),
                             (EXPECTED_ENTRY_LIMIT_SECONDS, f"the '{expected}' ops inbox entry"))
        except StepTimeout:
            if self.harness.deadline.remaining() <= 0:
                raise

    def inbox_rules(self) -> tuple[str, ...]:
        if self.fault is None:
            raise RuntimeError("the ops inbox cannot be judged before the fault is marked")
        return ops_inbox_rules_between(
            list(self._findings.values()), (self.fault.utc, self.harness.clock.moment().utc))

    def verify_probe(self) -> ProbeResult:
        """A last write and inbox read that must succeed, then every acknowledged write read back."""
        self.probe.write(self.harness.clock.moment().utc)
        self._read_inbox()
        return self.probe.verify(self.harness.clock.moment().utc)

    def operator_actions(self, recovery: Recovery) -> list[str]:
        """Every AWS change this run itself made between the end of the injection and the recovery."""
        if self.injected is None:
            raise RuntimeError("operator actions cannot be counted before the injection ended")
        return self.harness.aws.changes_between(self.injected.monotonic, recovery.recovered.monotonic)

    def _read_inbox(self) -> None:
        for finding in self.harness.api.findings():
            self._findings[json.dumps([finding.get("id"), finding.get("detectedAt")])] = finding

    def _try_write(self) -> bool:
        self.tally.sent += 1
        try:
            self.probe.write(self.harness.clock.moment().utc)
        except ServiceError as error:
            self.tally.failed += 1
            self.tally.injected_errors += error.fault == SERVE_ERRORS_FAULT
            return False
        return True
