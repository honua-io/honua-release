"""Stops a task while it runs an import, and proves the job ends cleanly with no partial layer."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import io
from typing import Any, ClassVar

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
JOB_FINISH_LIMIT_SECONDS = 1800.0
JOB_CANCEL_LIMIT_SECONDS = 300.0
JOB_FAILED_RULE = "background-job-failed"
CSV_HEADER = "name,longitude,latitude\n"
# A task runs up to two imports at once, so fewer could all land on one task.
IMPORTS_PER_TASK = 2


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
    # The database load alarms judge two periods of five minutes, so an import's alarm can come that late.
    quiet_inbox_seconds: ClassVar[float] = 660.0
    jobs: list[ImportJob] = field(default_factory=list)
    interrupted: list[ImportJob] = field(default_factory=list)
    published_services: set[str] = field(default_factory=set)
    verdicts: list[tuple[bool, str]] = field(default_factory=list)

    def prepare(self) -> None:
        """Queue enough imports to give every task one, so that whichever task is stopped is running one."""
        super().prepare()
        content = io.BytesIO("".join(job_rows(JOB_ROWS)).encode("ascii"))
        for index in range(IMPORTS_PER_TASK * len(self.harness.stack.running_task_arns())):
            table = f"gate_job_{self.context.client_token}_{index}".replace("-", "_")
            content.seek(0)
            self.jobs.append(ImportJob(
                submit_import(self.harness.api, table, (f"{table}.csv", content, "text/csv")), table))
        self.harness.deadline.wait_until(
            self._every_task_is_importing, (JOB_PROGRESS_LIMIT_SECONDS, "every task to be running an import"))

    def note_state_before_fault(self) -> None:
        super().note_state_before_fault()
        if not self._every_task_is_importing():
            raise RuntimeError("a task runs no import, so stopping it would interrupt nothing")

    def confirm_fault(self) -> None:
        """The stopped task must be one that was running an import."""
        super().confirm_fault()
        self.interrupted = [job for job in self.jobs
                            if job_status(job.state) == "Processing" and self._ran_on_stopped_task(job)]
        if not self.interrupted:
            raise RuntimeError("the stopped task was not running an import")

    def restored(self) -> bool:
        """The service is whole and another task has taken up the interrupted work; how long that takes to finish
        depends on the size of the import, not on the recovery."""
        if not super().restored():
            return False
        for job in self.interrupted:
            self._refresh(job)
        return all(job.is_over or (job_status(job.state) == "Processing" and not self._ran_on_stopped_task(job))
                   for job in self.interrupted)

    def gather_evidence(self) -> None:
        self.session.watch_until(self._all_jobs_are_over, (JOB_FINISH_LIMIT_SECONDS, "every import to end"))
        self.verdicts = [self._outcome_of(job) for job in self.jobs
                         if job in self.interrupted or job_status(job.state) != "Completed"]

    def _all_jobs_are_over(self) -> bool:
        for job in self.jobs:
            self._refresh(job)
        return all(job.is_over for job in self.jobs)

    def checks(self) -> dict[str, dict[str, Any]]:
        failed = [job.table for job in self.jobs if job_status(job.state) == "Failed"]
        reported = JOB_FAILED_RULE in self.session.inbox_rules()
        return {
            **super().checks(),
            "no_partial_layer": check(
                bool(self.verdicts) and all(clean for clean, _ in self.verdicts),
                "; ".join(detail for _, detail in self.verdicts)),
            "job_failure_reported": check(
                reported == bool(failed), f"{len(failed)} imports failed and the ops inbox "
                                          f"{'reports' if reported else 'does not report'} a failed job"),
        }

    def _outcome_of(self, job: ImportJob) -> tuple[bool, str]:
        """Whether an import that was interrupted or failed ended without a partial layer, and how."""
        outcome = job_status(job.state)
        if outcome != "Completed":
            left = self._table_exists(job)
            return not left, f"the import ended {outcome} and left {'a' if left else 'no'} partial table"
        if self._ran_on_stopped_task(job):
            raise RuntimeError("the import completed on the stopped task, so nothing interrupted it; raise JOB_ROWS")
        rows = self._published_rows(job)
        return rows == JOB_ROWS, f"the import completed with {rows} of {JOB_ROWS} rows"

    def clean_up(self) -> None:
        super().clean_up()
        self._all_jobs_are_over()
        for job in self.jobs:
            if not job.is_over:
                self.harness.api.request("POST", f"/api/v1/admin/import/jobs/{job.job_id}/cancel")
        self.harness.deadline.wait_until(
            self._all_jobs_are_over, (JOB_CANCEL_LIMIT_SECONDS, "the cancelled imports to end"))
        for job in self.jobs:
            if job_status(job.state) == "Completed":
                self._remove(imported_table(job.state), job)

    def _remove(self, table: ImportedTable, job: ImportJob) -> None:
        if job.table in self.published_services:
            self.harness.api.request("DELETE", f"{CONNECTIONS_PATH}/{table.connection_id}/services/{job.table}")
        self.harness.api.request("DELETE", table.path)

    def _ran_on_stopped_task(self, job: ImportJob) -> bool:
        return job.state.get("instanceId") == self.target.rsplit("/", 1)[-1]

    def _refresh(self, job: ImportJob) -> None:
        job.state = read_job(self.harness.api, job.job_id)

    def _every_task_is_importing(self) -> bool:
        goal = self.spec.injection.parameters["targetProgressPct"]
        for job in self.jobs:
            self._refresh(job)
            if job.is_over:
                raise RuntimeError(f"an import ended {job_status(job.state)} before the fault; raise JOB_ROWS")
        busy = {job.state.get("instanceId") for job in self.jobs
                if job_status(job.state) == "Processing" and self._percent_done(job) >= goal}
        return {arn.rsplit("/", 1)[-1] for arn in self.harness.stack.running_task_arns()} <= busy

    @staticmethod
    def _percent_done(job: ImportJob) -> float:
        return 100 * (job.state.get("featuresProcessed") or 0) / JOB_ROWS

    def _published_rows(self, job: ImportJob) -> int:
        self.published_services.add(job.table)
        collection = publish_table(self.harness.api, imported_table(job.state), {
            "layerName": job.table, "serviceName": job.table, "srid": 4326})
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
