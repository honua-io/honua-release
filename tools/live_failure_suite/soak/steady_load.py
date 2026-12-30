"""Reads, new records, edits and small imports that go on through every fault of a soak."""

from __future__ import annotations

from dataclasses import dataclass
import io
import random
from typing import Any, Callable

from ..case_session import Harness
from ..probe_layer import BackgroundJob, import_job_path, submit_import
from ..service_api import ServiceError
from ..waiting import Deadline
from ..worker_job import job_rows
from .ledger import WriteLedger
from .load_lane import STEP_SECONDS, LoadLane
from .load_tally import LoadKind, LoadTally
from .steady_import import SentRows, SteadyImport, rows_checksum

IMPORT_EVERY_SECONDS = 120.0
IMPORT_ROWS = 50_000
IMPORTS_END_LIMIT_SECONDS = 1200.0
# How long the load must have been answered without an error before the install counts as back to normal.
QUIET_SECONDS = 120.0
# Half of what the load sends in that time, for answers that take longer than a step.
_ANSWERS = QUIET_SECONDS / STEP_SECONDS / 2
LEAST_SUCCESSES = {LoadKind.READ: _ANSWERS / 2, LoadKind.CREATE: _ANSWERS / 4, LoadKind.EDIT: _ANSWERS / 4,
                   LoadKind.IMPORT: 1}
# A request that gets no answer gives up after ten seconds, so this long a silence means that the load itself hangs.
LONGEST_SILENCE_SECONDS = 60.0


@dataclass(frozen=True)
class LoadIdentity:
    # Names the records and tables of this run.
    token: str
    # Chooses the records to edit, so that a repeated soak edits the same ones.
    seed: int


class SteadyLoad:
    """Requests and imports in a lane each. All writes come from the one request lane, so their order is known."""

    def __init__(self, harness: Harness, identity: LoadIdentity) -> None:
        self._api, self._layer, self._clock = harness.api, harness.layer, harness.clock
        self._token = identity.token
        self._rng = random.Random(identity.seed)
        self._steps = ((LoadKind.READ, self._read), (LoadKind.CREATE, self._create),
                       (LoadKind.READ, self._read), (LoadKind.EDIT, self._edit))
        self._step_number = 0
        self._next_import_at = self._clock.monotonic()
        self._lanes = (LoadLane(self._clock, self._send_request), LoadLane(self._clock, self._follow_imports))
        self.ledger = WriteLedger()
        self.tally = LoadTally()
        self.imports: list[SteadyImport] = []
        self.unanswered_imports: list[str] = []

    def start(self) -> None:
        for lane in self._lanes:
            lane.start()

    def stop(self) -> None:
        for lane in self._lanes:
            lane.stop()

    def shortfalls(self) -> list[str]:
        """Why the load does not show a healthy install right now. Too few answers count like an error."""
        since = self._clock.monotonic() - QUIET_SECONDS
        failures, successes = self.tally.failures_since(since), self.tally.successes_since(since)
        problems = [f"{failures} requests failed"] if failures else []
        return problems + [f"only {successes[kind]} of at least {least:.0f} {kind.value}s succeeded"
                           for kind, least in LEAST_SUCCESSES.items() if successes[kind] < least]

    def finish_imports(self, deadline: Deadline) -> list[str]:
        """Every import the server accepted must complete: one that ends cleanly but failed is lost work."""
        def all_over() -> bool:
            self._advance_imports()
            return all(item.is_over for item in self.imports)

        problems = []
        try:
            deadline.wait_until(all_over, (IMPORTS_END_LIMIT_SECONDS, "every import of the load to end"))
        except RuntimeError as error:
            problems.append(str(error))
        problems += [f"import {item.outcome}" for item in self.imports if item.outcome]
        return problems if any(item.is_verified for item in self.imports) else [
            "no import of the load was read back in full", *problems]

    def to_dict(self) -> dict[str, Any]:
        return {**self.tally.to_dict(), "imports": len(self.imports),
                "importsReadBack": sum(item.is_verified for item in self.imports), "rowsPerImport": IMPORT_ROWS,
                "importsWithoutAnswer": self.unanswered_imports}

    def _send_request(self) -> None:
        kind, step = self._steps[self._step_number % len(self._steps)]
        if self._attempt(kind, step):
            self.tally.note_success(kind, self._clock.monotonic())
        self._step_number += 1

    def _follow_imports(self) -> None:
        now = self._clock.monotonic()
        if now >= self._next_import_at and all(item.is_over for item in self.imports):
            self._next_import_at = now + IMPORT_EVERY_SECONDS
            self._attempt(LoadKind.IMPORT, self._start_import)
        self._advance_imports()

    def _advance_imports(self) -> None:
        for item in self.imports:
            if not item.is_over and self._attempt(LoadKind.IMPORT, item.advance) and item.is_over and not item.problem:
                self.tally.note_success(LoadKind.IMPORT, self._clock.monotonic())

    def _attempt(self, kind: LoadKind, step: Callable[[], None]) -> bool:
        try:
            step()
        except Exception as error:  # noqa: BLE001
            self.tally.note_failure(kind, self._clock.monotonic(), error)
            return False
        return True

    def _read(self) -> None:
        self._layer.read_items()

    def _create(self) -> None:
        record_id, now = f"soak-{self._token}-{self._step_number}", self._clock.moment().utc
        self.ledger.sending(record_id, now)
        self.ledger.created(record_id, self._layer.write_load_feature(record_id, now))

    def _edit(self) -> None:
        editable = self.ledger.editable()
        if not editable:
            raise RuntimeError("no record was ever stored that could be edited")
        record_id, feature_id = self._rng.choice(editable)
        now = self._clock.moment().utc
        self.ledger.editing(record_id, now)
        self._layer.replace_feature(feature_id, record_id, now)
        self.ledger.edited(record_id, now)

    def _start_import(self) -> None:
        table = f"soak_import_{self._token}_{len(self.imports) + len(self.unanswered_imports)}".replace("-", "_")
        header, *rows = job_rows(IMPORT_ROWS)
        content = io.BytesIO("".join([header, *rows]).encode("ascii"))
        try:
            job_id = submit_import(self._api, table, (f"{table}.csv", content, "text/csv"))
        except ServiceError:
            self.unanswered_imports.append(table)
            raise
        self.imports.append(SteadyImport(self._api, table, BackgroundJob(import_job_path(job_id)), SentRows(
            IMPORT_ROWS, rows_checksum(row.rstrip("\n") for row in rows))))
