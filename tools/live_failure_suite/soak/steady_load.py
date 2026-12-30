"""Reads, new records, edits and small imports that go on through every fault of a soak."""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import random
import threading
from typing import Callable

from ..assertions import redact_value
from ..case_session import Harness
from ..probe_layer import BackgroundJob, drop_table, import_job_path, imported_table, submit_import
from ..service_api import ServiceError
from ..waiting import Deadline
from ..worker_job import job_rows
from .ledger import WriteLedger

STEP_SECONDS = 1.0
IMPORT_EVERY_SECONDS = 120.0
IMPORT_ROWS = 50_000
IMPORTS_END_LIMIT_SECONDS = 1200.0
MAX_ERROR_SAMPLES = 10


@dataclass
class SteadyImport(BackgroundJob):
    table: str = ""
    dropped: bool = False


@dataclass
class LoadTally:
    sent: int = 0
    failed_at: list[float] = field(default_factory=list)
    error_samples: list[str] = field(default_factory=list)

    def note_failure(self, at: float, error: Exception) -> None:
        self.failed_at.append(at)
        sample = str(redact_value(f"{type(error).__name__}: {error}"))
        if sample not in self.error_samples and len(self.error_samples) < MAX_ERROR_SAMPLES:
            self.error_samples.append(sample)

    def failures_since(self, started: float) -> int:
        return sum(at >= started for at in self.failed_at)


class SteadyLoad:
    """One request a second from one thread, so that the order of the writes is known."""

    def __init__(self, harness: Harness, ledger: WriteLedger, token: str) -> None:
        self._api, self._layer, self._clock = harness.api, harness.layer, harness.clock
        self._ledger = ledger
        self._token = token
        self._rng = random.Random(token)
        self._steps = (self._read, self._create, self._read, self._edit)
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._next_step_at = self._next_import_at = self._clock.monotonic()
        self._step_number = 0
        self.imports: list[SteadyImport] = []
        self.tally = LoadTally()

    def start(self) -> None:
        if self._clock.subscribe is not None:
            self._unsubscribe = self._clock.subscribe(self._run_due_steps)
            return
        self._thread = threading.Thread(target=self._run, name="soak-load", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._unsubscribe is not None:
            self._unsubscribe()
        if self._thread is not None:
            self._thread.join()

    def finish_imports(self, deadline: Deadline) -> list[str]:
        """Every import the server accepted must complete: one that ends cleanly but failed is lost work."""
        def all_over() -> bool:
            for job in self.imports:
                self._follow(job)
            return all(job.is_over for job in self.imports)

        problems = []
        try:
            deadline.wait_until(all_over, (IMPORTS_END_LIMIT_SECONDS, "every import of the load to end"))
        except RuntimeError as error:
            problems.append(str(error))
        unfinished = [f"{job.table} is {job.status or 'unknown'}" for job in self.imports if job.status != "Completed"]
        kept = [job.table for job in self.imports if job.status == "Completed" and not job.dropped]
        problems += [f"imports of the load did not complete: {', '.join(unfinished)}"] if unfinished else []
        problems += [f"imported tables were left behind: {', '.join(kept)}"] if kept else []
        return problems if self.imports else ["the load ran no import"]

    def _run(self) -> None:
        while not self._stopped.wait(max(self._next_step_at - self._clock.monotonic(), 0)):
            self._run_due_steps()

    def _run_due_steps(self) -> None:
        """At most one step a call, so that an outage does not end in a burst of requests."""
        now = self._clock.monotonic()
        if now < self._next_step_at:
            return
        self._next_step_at = max(self._next_step_at + STEP_SECONDS, now)
        self._attempt(self._steps[self._step_number % len(self._steps)])
        self._step_number += 1
        if now >= self._next_import_at and all(job.is_over for job in self.imports):
            self._next_import_at = now + IMPORT_EVERY_SECONDS
            self._attempt(self._start_import)
        for job in self.imports:
            if not (job.is_over and (job.dropped or job.status != "Completed")):
                self._attempt(lambda current=job: self._follow(current))

    def _attempt(self, step: Callable[[], None]) -> None:
        self.tally.sent += 1
        try:
            step()
        except Exception as error:  # noqa: BLE001
            self.tally.note_failure(self._clock.monotonic(), error)

    def _read(self) -> None:
        self._layer.read_items()

    def _create(self) -> None:
        record_id, now = f"soak-{self._token}-{self._step_number}", self._clock.moment().utc
        self._ledger.sending(record_id, now)
        self._ledger.created(record_id, self._layer.write_load_feature(record_id, now))

    def _edit(self) -> None:
        editable = self._ledger.editable()
        if not editable:
            return
        record_id, feature_id = self._rng.choice(editable)
        now = self._clock.moment().utc
        self._ledger.editing(record_id, now)
        self._layer.replace_feature(feature_id, record_id, now)
        self._ledger.edited(record_id, now)

    def _start_import(self) -> None:
        table = f"soak_import_{self._token}_{self._step_number}".replace("-", "_")
        content = io.BytesIO("".join(job_rows(IMPORT_ROWS)).encode("ascii"))
        job_id = submit_import(self._api, table, (f"{table}.csv", content, "text/csv"))
        self.imports.append(SteadyImport(import_job_path(job_id), table=table))

    def _follow(self, job: SteadyImport) -> None:
        """A completed import's table is dropped at once, because the test database is small."""
        if not job.is_over:
            job.refresh(self._api)
        if job.status == "Completed" and not job.dropped:
            try:
                drop_table(self._api, imported_table(job.state))
            except ServiceError as error:
                if not error.is_transient:
                    raise
                return
            job.dropped = True
