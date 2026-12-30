"""Independent background paced load driver for mixed read/write scaling tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import random
import threading
from typing import Callable

from .assertions import redact_value
from .probe_layer import ProbeLayer
from .service_api import ServiceError
from .waiting import Clock

MAX_LOAD_ERROR_SAMPLES = 5
MAX_CONCURRENCY = 32
PACER_SLICE_SECONDS = 0.05
MAX_CATCHUP_SECONDS = 6.0
READ = "read"
WRITE = "write"
PHASE_STEADY = "steady"
PHASE_UPDATING = "updating"
PHASE_POST_UPDATE = "post_update"
PHASE_SCALING_IN = "scaling_in"


@dataclass(frozen=True)
class MixedLoadConfig:
    """Bounded concurrency, read/write mix, per-target request rates, and error-rate ceiling."""

    concurrency: int
    reads_per_write: int
    requests_per_target_per_minute: float
    scale_in_requests_per_target_per_minute: float
    max_error_rate: float
    verify_write_sample: int = 50

    def __post_init__(self) -> None:
        if self.concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        if self.reads_per_write < 1:
            raise ValueError("reads_per_write must be at least 1")
        if self.requests_per_target_per_minute <= 0:
            raise ValueError("requests_per_target_per_minute must be positive")
        if self.scale_in_requests_per_target_per_minute <= 0:
            raise ValueError("scale_in_requests_per_target_per_minute must be positive")
        if self.scale_in_requests_per_target_per_minute >= self.requests_per_target_per_minute:
            raise ValueError("scale_in_requests_per_target_per_minute must be below requests_per_target_per_minute")
        if not (0.0 <= self.max_error_rate <= 1.0):
            raise ValueError("max_error_rate must be between 0.0 and 1.0")
        if self.verify_write_sample < 1:
            raise ValueError("verify_write_sample must be at least 1")


@dataclass(frozen=True)
class LoadTarget:
    layer: ProbeLayer
    probe_id: str
    target_count: int


@dataclass(frozen=True)
class SampledLoadWrite:
    feature_id: str
    probe_id: str
    written_at: str


@dataclass(frozen=True)
class _RequestOutcome:
    kind: str
    phase: str
    error: str
    sample: SampledLoadWrite | None


@dataclass
class _WriteReservoir:
    limit: int
    seen: int = 0
    items: list[SampledLoadWrite] = field(default_factory=list)

    def add(self, sample: SampledLoadWrite, rng: random.Random) -> None:
        self.seen += 1
        if len(self.items) < self.limit:
            self.items.append(sample)
            return
        slot = rng.randrange(self.seen)
        if slot < self.limit:
            self.items[slot] = sample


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

    def record_read(self, error: str = "") -> None:
        self.reads_sent += 1
        self.reads_failed += int(bool(error))
        self._note_error(error)

    def record_write(self, error: str = "") -> None:
        self.writes_sent += 1
        self.writes_failed += int(bool(error))
        self._note_error(error)

    def copy(self) -> MixedLoadTally:
        return MixedLoadTally(
            reads_sent=self.reads_sent,
            reads_failed=self.reads_failed,
            writes_sent=self.writes_sent,
            writes_failed=self.writes_failed,
            peak_in_flight=self.peak_in_flight,
            error_samples=list(self.error_samples),
        )

    def _note_error(self, error: str) -> None:
        if error and len(self.error_samples) < MAX_LOAD_ERROR_SAMPLES and error not in self.error_samples:
            self.error_samples.append(error)


@dataclass(frozen=True)
class LoadSnapshot:
    overall: MixedLoadTally
    during_update: MixedLoadTally
    during_scale_in: MixedLoadTally
    peak_in_flight: int
    target_rpm: float
    scale_in_rpm: float


class MixedLoadDriver:
    """Generates paced concurrent read/write traffic independently of the suite polling loop."""

    def __init__(self, target: LoadTarget, config: MixedLoadConfig, clock: Clock) -> None:
        self._target = target
        self._config = config
        self._clock = clock
        targets = max(target.target_count, 1)
        self._concurrency = min(config.concurrency * targets, MAX_CONCURRENCY)
        self._target_rpm = config.requests_per_target_per_minute * targets
        self._scale_in_rpm = config.scale_in_requests_per_target_per_minute * targets
        self._interval = 60.0 / self._target_rpm
        self._stop = threading.Event()
        self._condition = threading.Condition()
        self._slots = threading.Semaphore(self._concurrency)
        self._pool: ThreadPoolExecutor | None = None
        self._pacer: threading.Thread | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._next_due = 0.0
        self._next_index = 0
        self._pending = 0
        self._active = 0
        self._peak_in_flight = 0
        self._phase = PHASE_STEADY
        self._overall = MixedLoadTally()
        self._during_update = MixedLoadTally()
        self._during_scale_in = MixedLoadTally()
        self._rng = random.Random(0)
        update_quota = max(config.verify_write_sample // 2, 1)
        remaining = max(config.verify_write_sample - update_quota, 2)
        scale_in_quota = max(remaining // 2, 1)
        steady_quota = max(remaining - scale_in_quota, 1)
        self._steady_writes = _WriteReservoir(steady_quota)
        self._update_writes = _WriteReservoir(update_quota)
        self._scale_in_writes = _WriteReservoir(scale_in_quota)

    def start(self) -> None:
        if self._pacer is not None:
            return
        self._stop.clear()
        self._next_due = self._clock.monotonic()
        self._pool = ThreadPoolExecutor(max_workers=self._concurrency)
        self._pacer = threading.Thread(target=self._pace, name="mixed-load-pacer", daemon=True)
        self._pacer.start()
        if self._clock.subscribe is not None:
            self._unsubscribe = self._clock.subscribe(self._sync_virtual_clock)

    def mark_update_started(self) -> None:
        with self._condition:
            self._phase = PHASE_UPDATING

    def mark_update_recovered(self) -> None:
        with self._condition:
            self._phase = PHASE_POST_UPDATE

    def enter_scale_in(self) -> None:
        with self._condition:
            self._phase = PHASE_SCALING_IN
            self._interval = 60.0 / self._scale_in_rpm
            self._next_due = max(self._next_due, self._clock.monotonic())
            self._condition.notify_all()

    def stop(self) -> None:
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            unsubscribe()
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        pacer, self._pacer = self._pacer, None
        if pacer is not None:
            pacer.join()
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)

    def snapshot(self) -> LoadSnapshot:
        with self._condition:
            overall = self._overall.copy()
            during_update = self._during_update.copy()
            during_scale_in = self._during_scale_in.copy()
            for tally in (overall, during_update, during_scale_in):
                tally.peak_in_flight = self._peak_in_flight
            return LoadSnapshot(
                overall, during_update, during_scale_in, self._peak_in_flight, self._target_rpm, self._scale_in_rpm
            )

    def sampled_writes(self) -> tuple[SampledLoadWrite, ...]:
        with self._condition:
            return tuple([*self._steady_writes.items, *self._update_writes.items, *self._scale_in_writes.items])

    def _sync_virtual_clock(self) -> None:
        target = self._clock.monotonic()
        with self._condition:
            self._condition.notify_all()
            self._condition.wait_for(
                lambda: self._stop.is_set() or (self._next_due > target and self._pending == 0)
            )

    def _pace(self) -> None:
        while not self._stop.is_set():
            now = self._clock.monotonic()
            with self._condition:
                next_due = self._next_due
            if now < next_due:
                self._wait_for_due(now, next_due)
                continue
            if not self._acquire_slot():
                continue
            self._dispatch_next(now)
        with self._condition:
            self._condition.notify_all()

    def _wait_for_due(self, now: float, next_due: float) -> None:
        delay = min(next_due - now, PACER_SLICE_SECONDS)
        with self._condition:
            self._condition.notify_all()
            self._condition.wait(timeout=delay)

    def _acquire_slot(self) -> bool:
        return self._slots.acquire(timeout=PACER_SLICE_SECONDS)

    def _dispatch_next(self, now: float) -> None:
        index = self._next_index
        self._next_index += 1
        kind = WRITE if index % (self._config.reads_per_write + 1) == 0 else READ
        with self._condition:
            self._pending += 1
            self._next_due += self._interval
            if now - self._next_due > MAX_CATCHUP_SECONDS:
                self._next_due = now
        assert self._pool is not None
        self._pool.submit(self._execute, kind, index)

    def _execute(self, kind: str, index: int) -> None:
        phase = self._enter_active()
        error, sample = "", None
        try:
            sample = self._send(kind, index)
        except ServiceError as exc:
            error = str(redact_value(str(exc)))
        except Exception as exc:  # noqa: BLE001
            error = str(redact_value(f"{type(exc).__name__}: {exc}"))
        finally:
            self._finish_active(_RequestOutcome(kind, phase, error, sample))

    def _send(self, kind: str, index: int) -> SampledLoadWrite | None:
        if kind == READ:
            self._target.layer.read_items()
            return None
        probe_id = f"{self._target.probe_id}-load-{index}"
        written_at = self._clock.moment().utc
        feature_id = self._target.layer.write_load_feature(probe_id, written_at)
        return SampledLoadWrite(feature_id, probe_id, written_at)

    def _enter_active(self) -> str:
        with self._condition:
            self._active += 1
            self._peak_in_flight = max(self._peak_in_flight, self._active)
            return self._phase

    def _finish_active(self, outcome: _RequestOutcome) -> None:
        with self._condition:
            self._active -= 1
            self._pending -= 1
            self._record_tally(self._overall, outcome)
            if outcome.phase == PHASE_UPDATING or self._phase == PHASE_UPDATING:
                self._record_tally(self._during_update, outcome)
            if outcome.phase == PHASE_SCALING_IN or self._phase == PHASE_SCALING_IN:
                self._record_tally(self._during_scale_in, outcome)
            if outcome.sample is not None:
                self._record_sample(outcome.phase, outcome.sample)
            self._slots.release()
            if self._pending == 0:
                self._condition.notify_all()

    def _record_tally(self, tally: MixedLoadTally, outcome: _RequestOutcome) -> None:
        if outcome.kind == WRITE:
            tally.record_write(outcome.error)
        else:
            tally.record_read(outcome.error)

    def _record_sample(self, phase: str, sample: SampledLoadWrite) -> None:
        if phase == PHASE_UPDATING:
            reservoir = self._update_writes
        elif phase == PHASE_SCALING_IN:
            reservoir = self._scale_in_writes
        else:
            reservoir = self._steady_writes
        reservoir.add(sample, self._rng)
