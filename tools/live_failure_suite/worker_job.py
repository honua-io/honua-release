"""Stops a task while it runs an import, and proves the job ends cleanly with no partial layer."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import partial
import io
from typing import Any, ClassVar

from .probe_layer import (
    BackgroundJob,
    import_job_path,
    imported_table,
    published_collection,
    start_publishing,
    submit_import,
)
from .procedures import TaskKill, check
from .service_api import COLLECTIONS_PATH, CONNECTIONS_PATH, ServiceError

JOB_ROWS = 1_000_000
JOB_PROGRESS_LIMIT_SECONDS = 900.0
JOB_FINISH_LIMIT_SECONDS = 1800.0
JOB_CANCEL_LIMIT_SECONDS = 300.0
# The server allows 200 microseconds a row for the copy it may have to make.
PUBLISH_LIMIT_SECONDS = 600.0
JOB_FAILED_RULE = "background-job-failed"
CSV_HEADER = "name,longitude,latitude\n"
# A task runs up to two imports at once, so fewer could all land on one task.
IMPORTS_PER_TASK = 2


def job_rows(count: int) -> Iterator[str]:
    yield CSV_HEADER
    for row in range(count):
        yield f"row-{row},{-160 + (row % 5000) / 1000:.4f},{19 + (row % 3000) / 1000:.4f}\n"


@dataclass(kw_only=True)
class ImportJob(BackgroundJob):
    """One import, and the publication of the table it made."""

    table: str
    queued: float
    publication: BackgroundJob | None = None

    @property
    def rows_done(self) -> int:
        return self.state.get("featuresProcessed") or 0


@dataclass
class WorkerKilledMidJob(TaskKill):
    # The database load alarms judge two periods of five minutes, so an import's alarm can come that late.
    quiet_inbox_seconds: ClassVar[float] = 660.0
    jobs: list[ImportJob] = field(default_factory=list)
    interrupted: list[ImportJob] = field(default_factory=list)
    progress_at_fault: list[dict[str, Any]] = field(default_factory=list)
    verdicts: list[tuple[bool, str]] = field(default_factory=list)

    def prepare(self) -> None:
        """Queue enough imports to give every task one, so that whichever task is stopped is running one."""
        super().prepare()
        content = io.BytesIO("".join(job_rows(JOB_ROWS)).encode("ascii"))
        for index in range(IMPORTS_PER_TASK * len(self.harness.stack.running_task_arns())):
            table = f"gate_job_{self.context.client_token}_{index}".replace("-", "_")
            content.seek(0)
            job_id = submit_import(self.harness.api, table, (f"{table}.csv", content, "text/csv"))
            self.jobs.append(ImportJob(
                import_job_path(job_id), table=table, queued=self.harness.clock.monotonic()))
        self.harness.deadline.wait_until(
            self._every_task_is_importing, (JOB_PROGRESS_LIMIT_SECONDS, "every task to be running an import"))

    def note_state_before_fault(self) -> None:
        super().note_state_before_fault()
        if not self._every_task_is_importing():
            raise RuntimeError("a task runs no import, so stopping it would interrupt nothing")
        now = self.harness.clock.monotonic()
        self.progress_at_fault = [
            {"rowsProcessed": job.rows_done, "secondsSinceQueued": round(now - job.queued, 1)} for job in self.jobs]

    def confirm_fault(self) -> None:
        """The stopped task must be one that was running an import."""
        super().confirm_fault()
        self.interrupted = [job for job in self.jobs
                            if job.status == "Processing" and self._ran_on_stopped_task(job)]
        if not self.interrupted:
            raise RuntimeError("the stopped task was not running an import")

    def restored(self) -> bool:
        """The service is whole and another task has taken up the interrupted work; how long that takes to finish
        depends on the size of the import, not on the recovery."""
        if not super().restored():
            return False
        for job in self.interrupted:
            job.refresh(self.harness.api)
        return all(job.is_over or (job.status == "Processing" and not self._ran_on_stopped_task(job))
                   for job in self.interrupted)

    def gather_evidence(self) -> None:
        self.session.watch_until(self._all_jobs_are_over, (JOB_FINISH_LIMIT_SECONDS, "every import to end"))
        self.verdicts = [self._outcome_of(job) for job in self.jobs
                         if job in self.interrupted or job.status != "Completed"]

    def _all_jobs_are_over(self) -> bool:
        for job in self.jobs:
            job.refresh(self.harness.api)
        return all(job.is_over for job in self.jobs)

    def checks(self) -> dict[str, dict[str, Any]]:
        failed = [job.table for job in self.jobs if job.status == "Failed"]
        reported = JOB_FAILED_RULE in self.session.inbox_kinds()
        return {
            **super().checks(),
            "no_partial_layer": {
                **check(bool(self.verdicts) and all(clean for clean, _ in self.verdicts),
                        "; ".join(detail for _, detail in self.verdicts)),
                "measured": self.progress_at_fault},
            "job_failure_reported": check(
                reported == bool(failed), f"{len(failed)} imports failed and the ops inbox "
                                          f"{'reports' if reported else 'does not report'} a failed job"),
        }

    def _outcome_of(self, job: ImportJob) -> tuple[bool, str]:
        """Whether an import that was interrupted or failed ended without a partial layer, and how."""
        if job.status == "Cancelled":
            return False, "the import ended Cancelled, although nobody cancelled it"
        if job.status != "Completed":
            left = self._table_exists(job)
            return not left, f"the import ended {job.status} and left {'a' if left else 'no'} partial table"
        if self._ran_on_stopped_task(job):
            raise RuntimeError("the import completed on the stopped task, so nothing interrupted it; raise JOB_ROWS; "
                               f"progress at the fault: {self.progress_at_fault}")
        rows = self._published_rows(job)
        return rows == JOB_ROWS, f"the import completed with {rows} of {JOB_ROWS} rows"

    def clean_up(self) -> None:
        """Takes every step whatever became of the others, so that one failure leaves as little behind as possible."""
        steps = [super().clean_up]
        for undo in (self._cancel, self._unpublish, self._drop):
            steps += [partial(undo, job) for job in self.jobs]
        problems = []
        for step in steps:
            try:
                step()
            except Exception as error:  # noqa: BLE001
                problems.append(f"{type(error).__name__}: {error}")
        if problems:
            raise RuntimeError("; ".join(problems))

    def _cancel(self, job: ImportJob) -> None:
        job.refresh(self.harness.api)
        if not job.is_over:
            self.harness.api.request("POST", f"{job.path}/cancel")

    def _unpublish(self, job: ImportJob) -> None:
        if job.publication is None:
            return
        self._wait_for(job.publication, (PUBLISH_LIMIT_SECONDS, "a table's publication to end"))
        if job.publication.status == "Completed":
            connection = imported_table(job.state).connection_id
            self.harness.api.request("DELETE", f"{CONNECTIONS_PATH}/{connection}/services/{job.table}")

    def _drop(self, job: ImportJob) -> None:
        """A table that a job is still publishing stays, because its publication could commit after the drop."""
        self._wait_for(job, (JOB_CANCEL_LIMIT_SECONDS, "a cancelled import to end"))
        if job.status == "Completed" and (job.publication is None or job.publication.is_over):
            self.harness.api.request("DELETE", imported_table(job.state).path)

    def _wait_for(self, job: BackgroundJob, limit: tuple[float, str]) -> None:
        self.harness.deadline.wait_until(partial(self._has_ended, job), limit)

    def _has_ended(self, job: BackgroundJob) -> bool:
        if not job.is_over:
            job.refresh(self.harness.api)
        return job.is_over

    def _ran_on_stopped_task(self, job: ImportJob) -> bool:
        return job.state.get("instanceId") == self.target.rsplit("/", 1)[-1]

    def _every_task_is_importing(self) -> bool:
        goal = self.spec.injection.parameters["targetProgressPct"]
        for job in self.jobs:
            job.refresh(self.harness.api)
            if job.is_over:
                raise RuntimeError(f"an import ended {job.status} before the fault; raise JOB_ROWS")
        busy = {job.state.get("instanceId") for job in self.jobs
                if job.status == "Processing" and 100 * job.rows_done / JOB_ROWS >= goal}
        return {arn.rsplit("/", 1)[-1] for arn in self.harness.stack.running_task_arns()} <= busy

    def _published_rows(self, job: ImportJob) -> int:
        job.publication = start_publishing(self.harness.api, imported_table(job.state), {
            "layerName": job.table, "serviceName": job.table, "srid": 4326})
        self.session.watch_until(
            partial(self._has_ended, job.publication), (PUBLISH_LIMIT_SECONDS, "the imported table to be published"))
        collection = published_collection(job.publication)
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
