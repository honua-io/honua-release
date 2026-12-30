"""Watches one case from its fault to recovery: probe writes, ops inbox, and time to recover."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import math
import threading
from typing import Any, Callable

from .assertions import DataProbe, redact_value
from .aws_calls import RecordedAws
from .cause_evidence import LOG_ACCESS, EvidenceSettings
from .gate_stack import GateStack
from .installer_update import InstallerUpdateScript
from .models import CaseSpec, ProbeResult
from .ops_inbox import InboxLog
from .phase_times import PhaseLog
from .probe_layer import ProbeLayer
from .readable_names import ReadableNames
from .server_log import READ_LOG_CALL
from .service_api import NO_ANSWER, ServiceApi, ServiceError
from .waiting import POLL_SECONDS, Clock, Deadline, Moment, StepTimeout

BASELINE_WRITES = 3
STEADY_CHECKS = 3
# Long enough to measure a recovery that misses its limit instead of only reporting a timeout.
RECOVERY_LIMIT_FACTOR = 3
EXPECTED_ENTRY_LIMIT_SECONDS = 600.0
SERVE_ERRORS_FAULT = "ServeErrors"
# A dropped connection that one immediate retry repairs within this time is not an outage.
DROPPED_CONNECTION_SECONDS = 5.0
# Automatic scaling may be adding or removing a task when the case takes its last look.
SCALING_LIMIT_SECONDS = 300.0
MAX_LOAD_ERROR_SAMPLES = 5


@dataclass(frozen=True)
class MixedLoadConfig:
    """Bounded concurrency, read/write ratio, burst size, and error-rate ceiling for mixed load."""

    concurrency: int
    reads_per_write: int
    burst_requests: int
    max_error_rate: float

    def __post_init__(self) -> None:
        if self.concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        if self.reads_per_write < 1:
            raise ValueError("reads_per_write must be at least 1")
        if self.burst_requests < 1:
            raise ValueError("burst_requests must be at least 1")
        if not (0.0 <= self.max_error_rate <= 1.0):
            raise ValueError("max_error_rate must be between 0.0 and 1.0")


@dataclass
class MixedLoadTally:
    """Aggregate outcomes of bounded concurrent mixed read/write load requests."""

    reads_sent: int = 0
    reads_failed: int = 0
    writes_sent: int = 0
    writes_failed: int = 0
    peak_in_flight: int = 0
    error_samples: list[str] = field(default_factory=list)

    @property
    def total_sent(self) -> int:
        return self.reads_sent + self.writes_sent

    @property
    def total_failed(self) -> int:
        return self.reads_failed + self.writes_failed

    @property
    def error_rate(self) -> float:
        return self.total_failed / self.total_sent if self.total_sent else 0.0

    def record(self, is_write: bool, error: str = "") -> None:
        if is_write:
            self.writes_sent += 1
            self.writes_failed += int(bool(error))
        else:
            self.reads_sent += 1
            self.reads_failed += int(bool(error))
        if error and len(self.error_samples) < MAX_LOAD_ERROR_SAMPLES and error not in self.error_samples:
            self.error_samples.append(error)

    def merge(self, other: MixedLoadTally) -> None:
        self.reads_sent += other.reads_sent
        self.reads_failed += other.reads_failed
        self.writes_sent += other.writes_sent
        self.writes_failed += other.writes_failed
        self.peak_in_flight = max(self.peak_in_flight, other.peak_in_flight)
        for sample in other.error_samples:
            if len(self.error_samples) < MAX_LOAD_ERROR_SAMPLES and sample not in self.error_samples:
                self.error_samples.append(sample)


@dataclass(frozen=True)
class Harness:
    """What every case works with."""

    aws: RecordedAws
    stack: GateStack
    api: ServiceApi
    layer: ProbeLayer
    deadline: Deadline
    inbox: InboxLog
    installer_update: InstallerUpdateScript
    evidence: EvidenceSettings = EvidenceSettings()
    phases: PhaseLog = field(default_factory=lambda: PhaseLog(Clock()))

    @property
    def clock(self) -> Clock:
        return self.deadline.clock

    def redacted(self, value: Any) -> Any:
        # Imported here, because the redaction imports this package.
        from gate_stack_evidence import redacted

        return redacted(ReadableNames(self.stack.alarm_ids()).in_value(value))

    def take_rig_faults(self) -> tuple[str, ...]:
        """What AWS refused the suite's own role since the last call, except the log while access to it is awaited."""
        return tuple(dict.fromkeys(
            str(refusal) for called, refusal in self.aws.take_refusals()
            if called != READ_LOG_CALL or not self.evidence.issues.is_open(LOG_ACCESS)))


@dataclass
class ProbeTally:
    """Probe writes since the fault, how many stayed unacknowledged, and how many met the injected error."""

    sent: int = 0
    failed: int = 0
    injected_errors: int = 0
    first_failure: Moment | None = None
    last_failure: Moment | None = None
    answered_again: Moment | None = None

    def note_acknowledged(self, at: Moment) -> None:
        if self.last_failure is not None and self.answered_again is None:
            self.answered_again = at

    def note_failed(self, started: Moment) -> None:
        self.failed += 1
        self.first_failure = self.first_failure or started
        self.last_failure, self.answered_again = started, None

    @property
    def interruption_seconds(self) -> float:
        """From the first failed write to the first acknowledged one after the last failure."""
        if self.first_failure is None:
            return 0.0
        if self.answered_again is None:
            return math.inf
        return self.answered_again.monotonic - self.first_failure.monotonic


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
    desired_tasks: int = 0
    relapse: list[str] = field(default_factory=list)
    tally: ProbeTally = field(default_factory=ProbeTally)
    outage_tally: ProbeTally = field(default_factory=ProbeTally)
    mixed_load: MixedLoadTally = field(default_factory=MixedLoadTally)
    # Called in every round, only to look; must not raise.
    observers: list[Callable[[], None]] = field(default_factory=list)

    def write_baseline(self) -> None:
        """Writes that must all succeed before anything is injected."""
        for _ in range(BASELINE_WRITES):
            self.probe.write(self.harness.clock.moment().utc)

    def mark_fault(self) -> None:
        self.fault = self.harness.clock.moment()
        self.tally = ProbeTally()
        self.mixed_load = MixedLoadTally()

    def run_mixed_load_burst(self, config: MixedLoadConfig) -> MixedLoadTally:
        """Send one bounded concurrent burst of mixed reads and writes and fold it into mixed_load."""
        burst = MixedLoadTally()
        lock = threading.Lock()
        in_flight = 0
        stride = config.reads_per_write + 1

        def send_one(index: int) -> None:
            nonlocal in_flight
            is_write = (index % stride) == 0
            with lock:
                in_flight += 1
                burst.peak_in_flight = max(burst.peak_in_flight, in_flight)
            error = self._send_load_request(is_write, index)
            with lock:
                in_flight -= 1
                burst.record(is_write, error)

        with ThreadPoolExecutor(max_workers=config.concurrency) as pool:
            list(pool.map(send_one, range(config.burst_requests)))
        self.mixed_load.merge(burst)
        return burst

    def _send_load_request(self, is_write: bool, index: int) -> str:
        try:
            if is_write:
                written_at = self.harness.clock.moment().utc
                self.harness.layer.write_load_feature(f"{self.probe.probe_id}-load-{index}", written_at)
            else:
                self.harness.layer.read_items()
        except ServiceError as error:
            return str(redact_value(str(error)))
        return ""

    def watch(self) -> bool:
        """One round: a probe write and an ops inbox read. Returns whether the write was acknowledged."""
        acknowledged = self._try_write()
        try:
            self.harness.inbox.read()
        except ServiceError:
            # An unreadable inbox is read again next round; the case still ends with a successful read.
            pass
        for observe in self.observers:
            observe()
        if self.recovery is not None and not self.relapse:
            self.relapse = self._health_problems_without_scaling()
        return acknowledged

    def _health_problems_without_scaling(self) -> list[str]:
        """A lost task that is replaced before the case's last look, while other tasks answer every write."""
        stack = self.harness.stack
        return stack.health_problems() if stack.service()["desiredCount"] == self.desired_tasks else []

    def watch_until(self, reached: Callable[[], bool], limit: tuple[float, str]) -> None:
        def watched() -> bool:
            self.watch()
            return reached()

        self.harness.deadline.wait_until(watched, limit)

    def wait_for_recovery(self, restored: Callable[[], bool], monitoring_seconds: float = 0.0) -> Recovery:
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

        limit = self.spec.pass_rule.max_recovery_seconds * RECOVERY_LIMIT_FACTOR + monitoring_seconds
        self.harness.deadline.wait_until(recovered, (limit, "the install to recover"))
        self.recovery = Recovery(self.fault, steady[0])
        self.desired_tasks = self.harness.stack.service()["desiredCount"]
        self.outage_tally, self.tally = self.tally, ProbeTally()
        return self.recovery

    def require_lasting_recovery(self) -> None:
        """An install that breaks again while the case watches its inbox has not recovered. Only a change in the
        wanted number of tasks, which automatic scaling makes, earns it time to become whole."""
        problems: list[str] = []

        def healthy() -> bool:
            problems[:] = self.harness.stack.health_problems()
            return not problems

        scaling = self.harness.stack.service()["desiredCount"] != self.desired_tasks
        if not healthy() and scaling:
            try:
                self.watch_until(healthy, (SCALING_LIMIT_SECONDS, "a healthy install"))
            except StepTimeout as error:
                problems.append(str(error))
        problems += self.relapse
        if self.tally.failed:
            problems.append(f"{self.tally.failed} of {self.tally.sent} writes failed")
        if problems:
            raise RuntimeError(f"the install broke again after it recovered: {'; '.join(problems)}")

    def settle_inbox(self, quiet_seconds: float) -> None:
        """Wait for the entry the case expects, then give any other one time to show."""
        expected = self.spec.pass_rule.expected_ops_inbox_kind
        if expected is not None:
            self._await_entry(expected)
        quiet_until = self.harness.clock.monotonic() + quiet_seconds
        self.watch_until(lambda: self.harness.clock.monotonic() >= quiet_until,
                         (quiet_seconds + POLL_SECONDS, "the ops inbox to settle"))

    def _await_entry(self, expected: str) -> None:
        try:
            self.watch_until(lambda: expected in self.inbox_kinds(),
                             (EXPECTED_ENTRY_LIMIT_SECONDS, f"the '{expected}' ops inbox entry"))
        except StepTimeout:
            if self.harness.deadline.remaining() <= 0:
                raise

    def inbox_kinds(self) -> tuple[str, ...]:
        return self.harness.inbox.kinds_between(self.window())

    def judged_inbox_entries(self) -> list[dict[str, Any]]:
        return self.harness.inbox.judge(self.window())

    def window(self) -> tuple[str, str]:
        if self.fault is None:
            raise RuntimeError("the ops inbox cannot be judged before the fault is marked")
        return self.fault.utc, self.harness.clock.moment().utc

    def verify_probe(self) -> ProbeResult:
        """A last write and inbox read that must succeed, then every acknowledged write read back."""
        self.probe.write(self.harness.clock.moment().utc)
        self.harness.inbox.read_in_full(self.harness.deadline)
        return self.probe.verify(
            self.harness.clock.moment().utc, lambda: self.harness.deadline.require_time("reading the writes back"))

    def operator_actions(self, recovery: Recovery) -> list[str]:
        """Every AWS change this run itself made between the end of the injection and the recovery."""
        if self.injected is None:
            raise RuntimeError("operator actions cannot be counted before the injection ended")
        return self.harness.aws.changes_between(self.injected.monotonic, recovery.recovered.monotonic)

    def _try_write(self) -> bool:
        self.tally.sent += 1
        started = self.harness.clock.moment()
        acknowledged = self._write_is_acknowledged()
        if acknowledged:
            self.tally.note_acknowledged(self.harness.clock.moment())
        else:
            self.tally.note_failed(started)
        return acknowledged

    def _write_is_acknowledged(self) -> bool:
        """Write once, and once more only if nothing answered. An error answer or a longer gap has failed."""
        started = self.harness.clock.monotonic()
        error = self._write_error()
        if error is not None and error.status == NO_ANSWER:
            error = self._write_error()
            if error is None and self.harness.clock.monotonic() - started <= DROPPED_CONNECTION_SECONDS:
                return True
        elif error is None:
            return True
        self.tally.injected_errors += error is not None and error.fault == SERVE_ERRORS_FAULT
        return False

    def _write_error(self) -> ServiceError | None:
        try:
            self.probe.write(self.harness.clock.moment().utc)
        except ServiceError as error:
            return error
        return None
