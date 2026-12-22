"""Stops a task while it runs an import, and proves the job ends cleanly with no partial layer."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import io
from typing import Any

from .probe_layer import (
    TERMINAL_JOB_STATUSES,
    ImportedTable,
    imported_table,
    job_status,
    publish_table,
    read_job,
    submit_import,
)
from .procedures import TaskKill, check
from .service_api import COLLECTIONS_PATH, CONNECTIONS_PATH, ServiceError

JOB_ROWS = 1_000_000
JOB_PROGRESS_LIMIT_SECONDS = 900.0
CSV_HEADER = "name,longitude,latitude\n"


def job_rows(count: int) -> Iterator[str]:
    yield CSV_HEADER
    for row in range(count):
        yield f"row-{row},{-160 + (row % 5000) / 1000:.4f},{19 + (row % 3000) / 1000:.4f}\n"


@dataclass
class ImportJob:
    """One running import, with the last state read while the fault was still ahead of it."""

    job_id: str
    table: str
    state: dict[str, Any] = field(default_factory=dict)

    @property
    def is_over(self) -> bool:
        return job_status(self.state) in TERMINAL_JOB_STATUSES


@dataclass
class WorkerKilledMidJob(TaskKill):
    jobs: list[ImportJob] = field(default_factory=list)
    interrupted: ImportJob | None = None
    published_service: str = ""

    def prepare(self) -> None:
        """Queue one import per running task, so that whichever task is stopped is running one."""
        super().prepare()
        content = io.BytesIO("".join(job_rows(JOB_ROWS)).encode("ascii"))
        for index in range(len(self.harness.stack.running_task_arns())):
            table = f"gate_job_{self.context.client_token}_{index}".replace("-", "_")
            content.seek(0)
            self.jobs.append(ImportJob(
                submit_import(self.harness.api, table, (f"{table}.csv", content, "text/csv")), table))
        self.harness.deadline.wait_until(
            self._every_job_underway, (JOB_PROGRESS_LIMIT_SECONDS, "every import to pass its target progress"))

    def confirm_fault(self) -> None:
        """The stopped task must be one that was running an import."""
        super().confirm_fault()
        self.interrupted = next((job for job in self.jobs if self._ran_on_stopped_task(job)), None)
        if self.interrupted is None:
            raise RuntimeError("the stopped task was not running an import")

    def restored(self) -> bool:
        if not super().restored():
            return False
        for job in self.jobs:
            self._refresh(job)
        return all(job.is_over for job in self.jobs)

    def checks(self) -> dict[str, dict[str, Any]]:
        if self.interrupted is None:
            raise RuntimeError("no import was interrupted")
        outcome = job_status(self.interrupted.state)
        if outcome == "Completed" and self._ran_on_stopped_task(self.interrupted):
            raise RuntimeError("the import completed on the stopped task, so nothing interrupted it; raise JOB_ROWS")
        if outcome == "Completed":
            rows = self._published_rows(imported_table(self.interrupted.state))
            verdict = check(rows == JOB_ROWS, f"the import completed with {rows} of {JOB_ROWS} rows")
        else:
            left = self._table_exists(self.interrupted)
            verdict = check(not left, f"the import ended {outcome} and left {'a' if left else 'no'} partial table")
        return {**super().checks(), "no_partial_layer": verdict}

    def clean_up(self) -> None:
        super().clean_up()
        for job in self.jobs:
            self._refresh(job)
            if not job.is_over:
                self.harness.api.request("POST", f"/api/v1/admin/import/jobs/{job.job_id}/cancel")
            elif job_status(job.state) == "Completed":
                self._remove(imported_table(job.state), job)

    def _remove(self, table: ImportedTable, job: ImportJob) -> None:
        if self.published_service == job.table:
            self.harness.api.request(
                "DELETE", f"{CONNECTIONS_PATH}/{table.connection_id}/services/{self.published_service}")
        self.harness.api.request("DELETE", table.path)

    def _ran_on_stopped_task(self, job: ImportJob) -> bool:
        return job.state.get("instanceId") == self.target.rsplit("/", 1)[-1]

    def _refresh(self, job: ImportJob) -> None:
        job.state = read_job(self.harness.api, job.job_id)

    def _every_job_underway(self) -> bool:
        goal = self.spec.injection.parameters["targetProgressPct"]
        for job in self.jobs:
            self._refresh(job)
            if job.is_over:
                raise RuntimeError(f"an import ended {job_status(job.state)} before the fault; raise JOB_ROWS")
        workers = {job.state.get("instanceId") for job in self.jobs}
        if len(workers) != len(self.jobs):
            return False
        return all(job_status(job.state) == "Processing" and self._percent_done(job) >= goal
                   for job in self.jobs)

    @staticmethod
    def _percent_done(job: ImportJob) -> float:
        return 100 * (job.state.get("featuresProcessed") or 0) / JOB_ROWS

    def _published_rows(self, table: ImportedTable) -> int:
        if self.interrupted is None:
            raise RuntimeError("no import was interrupted")
        self.published_service = self.interrupted.table
        collection = publish_table(self.harness.api, table, {
            "layerName": self.published_service, "serviceName": self.published_service, "srid": 4326})
        answer = self.harness.api.request("GET", f"{COLLECTIONS_PATH}/{collection}/items", params={"limit": 1})
        matched = answer.get("numberMatched")
        if not isinstance(matched, int):
            raise ServiceError("the imported layer reports no row count")
        return matched

    def _table_exists(self, job: ImportJob) -> bool:
        """Looks for the requested name in every table of the import connection, under any prefix or suffix."""
        connections = self.harness.api.request("GET", CONNECTIONS_PATH)
        found = connections if isinstance(connections, list) else connections.get("connections")
        importing = [item["connectionId"] for item in found if item.get("name") == "Imported data"]
        if len(importing) != 1:
            raise ServiceError("cannot find the connection imports are stored in")
        tables = self.harness.api.request("GET", f"{CONNECTIONS_PATH}/{importing[0]}/tables").get("tables")
        if not isinstance(tables, list):
            raise ServiceError("the import connection lists no tables")
        return any(job.table in str(item.get("table", "")) for item in tables)
