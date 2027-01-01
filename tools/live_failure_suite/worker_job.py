"""Stops a task gracefully while it runs an import, and proves the job is handed back or ends with no partial layer.

A worker that dies without a shutdown, so that its lease has to expire, is not covered."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
import io
from typing import Any, ClassVar

from .cause_evidence import EvidenceSource, Fact
from .phase_times import AWAITING_IMPORTS, COUNTING_ROWS, PUBLISHING
from .probe_layer import (
    BackgroundJob,
    drop_table,
    import_job_path,
    imported_table,
    published_collection,
    start_publishing,
    submit_import,
)
from .procedures import TaskKill, check
from .service_api import COLLECTIONS_PATH, CONNECTIONS_PATH, JOBS_PATH, NOT_FOUND, ServiceError
from .waiting import StepTimeout

# Seen on the smallest install, for each of two imports on one task: 133,000 rows in the 16 s since it was queued.
MEASURED_ROWS_PER_SECOND = 133_000 / 16
# From the last look at the import until its task is gone: AWS starts the experiment, the load balancer lets go of the
# task, and ECS kills it at the end of the installer's StopTimeout. The server goes on importing nearly all that time.
EXPERIMENT_START_SECONDS = 60
DEREGISTRATION_SECONDS = 30
STOP_TIMEOUT_SECONDS = 120
SECONDS_TO_OUTLAST = EXPERIMENT_START_SECONDS + DEREGISTRATION_SECONDS + STOP_TIMEOUT_SECONDS
# For a faster task than the measured one, and for the rows imported before the last look: the case waits until every
# import has some progress, then checks the install and writes its baseline. More would only fill the test database, which starts with 20 GB.
ROWS_MARGIN = 1.5
JOB_ROWS = int(round(MEASURED_ROWS_PER_SECOND * SECONDS_TO_OUTLAST * ROWS_MARGIN, -5))
# An import that still completed on the stopped task proves nothing; the next attempt imports this many times more.
MAX_ATTEMPTS = 2
RETRY_ROWS_FACTOR = 1.5
LARGEST_JOB_ROWS = int(JOB_ROWS * RETRY_ROWS_FACTOR ** (MAX_ATTEMPTS - 1))
# An attempt imports for about 15 minutes, publishes for about 15 and watches the inbox for 11.
RETRY_SECONDS = 3600.0
JOB_PROGRESS_LIMIT_SECONDS = 900.0
# The task that takes over starts from the first row, and shares the database with every other import.
JOB_FINISH_LIMIT_SECONDS = 4 * LARGEST_JOB_ROWS / MEASURED_ROWS_PER_SECOND
JOB_CANCEL_LIMIT_SECONDS = 300.0
# The server allows 200 microseconds a row for the copy it may have to make, after some time in the queue.
PUBLISH_LIMIT_SECONDS = 300.0 + 200e-6 * LARGEST_JOB_ROWS
# Counting millions of rows for the first time reads them from disk. The install's edge waits a minute for an answer.
COUNT_TIMEOUT_SECONDS = 60
COUNT_LIMIT_SECONDS = 300.0
# Another task may not know a layer yet that was published a moment ago.
LAYER_VISIBLE_SECONDS = 60.0
# The server's own word for an import that its task's shutdown ended; such an import keeps the id of that task.
INTERRUPTED_ERROR_CODE = "import.interrupted"
JOB_FAILED_RULE = "background-job-failed"
# The server lists the latest events only, and at most this many.
MOST_JOB_EVENTS = 500
CSV_HEADER = "name,longitude,latitude\n"
# A task runs up to two imports at once, so fewer could all land on one task.
IMPORTS_PER_TASK = 2


def job_rows(count: int) -> Iterator[str]:
    yield CSV_HEADER
    for row in range(count):
        yield f"row-{row},{-160 + (row % 5000) / 1000:.4f},{19 + (row % 3000) / 1000:.4f}\n"


def worker_of(event: dict[str, Any]) -> str:
    """The worker whose loss an event reports, by the name it claimed the job with."""
    return (event.get("metadata") or {}).get("worker.id", "")


@dataclass(kw_only=True)
class ImportJob(BackgroundJob):
    """One import, and the publication of the table it made."""

    table: str
    queued: float
    publication: BackgroundJob | None = None
    publish_answer_lost: bool = False
    published_rows: Any = None

    @property
    def job_id(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def rows_done(self) -> int:
        return self.state.get("featuresProcessed") or 0


@dataclass
class WorkerKilledMidJob(TaskKill):
    # The database load alarms judge two periods of five minutes, so an import's alarm can come that late.
    quiet_inbox_seconds: ClassVar[float] = 660.0
    max_attempts: ClassVar[int] = MAX_ATTEMPTS
    retry_seconds: ClassVar[float] = RETRY_SECONDS
    jobs: list[ImportJob] = field(default_factory=list)
    on_stopped_task: list[ImportJob] = field(default_factory=list)
    progress_at_fault: list[dict[str, Any]] = field(default_factory=list)
    verdicts: list[tuple[bool, str]] = field(default_factory=list)

    @property
    def first_rows(self) -> int:
        return JOB_ROWS

    @property
    def rows(self) -> int:
        return int(self.first_rows * RETRY_ROWS_FACTOR ** (self.context.attempt - 1))

    def prepare(self) -> None:
        """Queue enough imports to give every task one, so that whichever task is stopped is running one."""
        super().prepare()
        content = io.BytesIO()
        content.writelines(line.encode("ascii") for line in job_rows(self.rows))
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
        self.on_stopped_task = [job for job in self.jobs
                                if job.status == "Processing" and self._ran_on_stopped_task(job)]
        if not self.on_stopped_task:
            raise RuntimeError("the stopped task was not running an import")

    def restored(self) -> bool:
        """The service is whole and no import waits for the stopped task; how long another task takes to finish one
        depends on the size of the import, not on the recovery."""
        if not super().restored():
            return False
        for job in self.on_stopped_task:
            job.refresh(self.harness.api)
        return all(job.is_over or (job.status == "Processing" and not self._ran_on_stopped_task(job))
                   for job in self.on_stopped_task)

    def gather_evidence(self) -> None:
        self.harness.phases.enter(AWAITING_IMPORTS)
        self.session.watch_until(self._all_jobs_are_over, (JOB_FINISH_LIMIT_SECONDS, "every import to end"))
        self.verdicts = [self._outcome_of(job) for job in self.jobs
                         if job in self.on_stopped_task or job.status != "Completed"]

    def inconclusive(self) -> str:
        if all(job.status == "Completed" and self._ended_uninterrupted(job) for job in self.on_stopped_task):
            return "every import of the stopped task completed before the task was gone, so nothing interrupted it"
        return ""

    def notes(self) -> dict[str, Any]:
        return {
            "rowsPerImport": self.rows, "progressAtFault": self.progress_at_fault,
            "imports": [{"status": job.status, "ranOnStoppedTask": job in self.on_stopped_task,
                         "endedOnStoppedTask": self._ended_uninterrupted(job)} for job in self.jobs]}

    def learned_values(self) -> dict[str, tuple[str, ...]]:
        return {**super().learned_values(),
                "failed_job": tuple(job.job_id for job in self.jobs if job.status == "Failed"),
                "resumed_job": tuple(job.job_id for job in self.on_stopped_task if not self._ran_on_stopped_task(job))}

    def evidence_reads(self) -> dict[EvidenceSource, Callable[[], list[Fact]]]:
        return {EvidenceSource.JOB: lambda: [fact for job in self.jobs for fact in self._job_facts(job)]}

    def _job_facts(self, job: ImportJob) -> list[Fact]:
        """How the job ended, and the attempts its diagnostics list."""
        end = {"job": job.job_id, "status": job.status, "errorCode": job.state.get("errorCode") or "",
               "message": job.state.get("errorMessage") or "", "worker": job.state.get("instanceId") or ""}
        return [end, *({"at": event["timestamp"], "job": job.job_id, "message": event["message"],
                        "worker": worker_of(event)} for event in self._events_of(job))]

    def _events_of(self, job: ImportJob) -> list[dict[str, Any]]:
        return self.diagnostics_of(job)["events"]["items"]

    def diagnostics_of(self, job: ImportJob) -> dict[str, Any]:
        """What an operator who asks about the job can read; a job no runner kept has no diagnostics."""
        try:
            return self.harness.api.request(
                "GET", f"{JOBS_PATH}/{job.job_id}/diagnostics", params={"events": MOST_JOB_EVENTS})
        except ServiceError as error:
            if error.status != NOT_FOUND:
                raise
            return {"events": {"items": []}}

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
        """Whether an import of the stopped task, or one that failed, ended without a partial layer, and how."""
        if job.status == "Cancelled":
            return False, "the import ended Cancelled, although nobody cancelled it"
        if job.status != "Completed" and not self._was_interrupted(job):
            return False, f"an import that nothing interrupted ended {job.status} ({job.state.get('errorCode')})"
        if job.status != "Completed":
            left = self._table_exists(job)
            return not left, f"the import ended {job.status} and left {'a' if left else 'no'} partial table"
        rows, place = self._published_rows(job), " on the stopped task" if self._ran_on_stopped_task(job) else ""
        return rows == self.rows, f"the import completed with {rows} of {self.rows} rows{place}"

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
        if job.publish_answer_lost:
            self._remove_unanswered_service(job)
        if job.publication is None:
            return
        self._wait_for(job.publication, (PUBLISH_LIMIT_SECONDS, "a table's publication to end"))
        if job.publication.status == "Completed":
            self._remove_service(job)

    def _remove_service(self, job: ImportJob) -> None:
        connection = imported_table(job.state).connection_id
        self.harness.api.request("DELETE", f"{CONNECTIONS_PATH}/{connection}/services/{job.table}")

    def _remove_unanswered_service(self, job: ImportJob) -> None:
        """The server may have accepted the publication and still be working on it, or may never have seen it."""
        def removed() -> bool:
            try:
                self._remove_service(job)
            except ServiceError as error:
                if error.status == NOT_FOUND or error.is_transient:
                    return False
                raise
            return True

        try:
            self.harness.deadline.wait_until(removed, (PUBLISH_LIMIT_SECONDS, "a service that may have been published"))
        except StepTimeout:
            pass

    def _drop(self, job: ImportJob) -> None:
        """A table that a job is still publishing stays, because its publication could commit after the drop."""
        self._wait_for(job, (JOB_CANCEL_LIMIT_SECONDS, "a cancelled import to end"))
        if job.status == "Completed" and (job.publication is None or job.publication.is_over):
            drop_table(self.harness.api, imported_table(job.state))

    def _wait_for(self, job: BackgroundJob, limit: tuple[float, str]) -> None:
        self.harness.deadline.wait_until(partial(self._has_ended, job), limit)

    def _has_ended(self, job: BackgroundJob) -> bool:
        if not job.is_over:
            job.refresh(self.harness.api)
        return job.is_over

    def _ran_on_stopped_task(self, job: ImportJob) -> bool:
        return job.state.get("instanceId") == self.target.rsplit("/", 1)[-1]

    def _ended_uninterrupted(self, job: ImportJob) -> bool:
        """Whether an import came to its own end on the stopped task, before that task was gone."""
        return (job.is_over and self._ran_on_stopped_task(job)
                and job.state.get("errorCode") != INTERRUPTED_ERROR_CODE)

    def _was_interrupted(self, job: ImportJob) -> bool:
        moved = job in self.on_stopped_task and not self._ran_on_stopped_task(job)
        return moved or job.state.get("errorCode") == INTERRUPTED_ERROR_CODE

    def _every_task_is_importing(self) -> bool:
        goal = self.spec.injection.parameters["targetProgressPct"]
        for job in self.jobs:
            job.refresh(self.harness.api)
            if job.is_over:
                raise RuntimeError(f"an import ended {job.status} before the fault; raise JOB_ROWS")
        busy = {job.state.get("instanceId") for job in self.jobs
                if job.status == "Processing" and 100 * job.rows_done / self.rows >= goal}
        return {arn.rsplit("/", 1)[-1] for arn in self.harness.stack.running_task_arns()} <= busy

    def _published_rows(self, job: ImportJob) -> int:
        self.harness.phases.enter(PUBLISHING)
        try:
            job.publication = start_publishing(self.harness.api, imported_table(job.state), {
                "layerName": job.table, "serviceName": job.table, "srid": 4326})
        except ServiceError as error:
            job.publish_answer_lost = error.is_transient
            raise
        self.session.watch_until(
            partial(self._has_ended, job.publication), (PUBLISH_LIMIT_SECONDS, "the imported table to be published"))
        collection = published_collection(job.publication)
        self.harness.phases.enter(COUNTING_ROWS)
        visible_by = self.harness.clock.monotonic() + LAYER_VISIBLE_SECONDS

        def counted() -> bool:
            may_be_unknown = self.harness.clock.monotonic() < visible_by
            return self._count(collection, job, (NOT_FOUND,) if may_be_unknown else ())

        self.session.watch_until(counted, (COUNT_LIMIT_SECONDS, "a count of the rows"))
        if not isinstance(job.published_rows, int):
            raise ServiceError("the imported layer reports no row count")
        return job.published_rows

    def _count(self, collection: str, job: ImportJob, passing_statuses: tuple[int, ...]) -> bool:
        """Whether the service answered; a count that took too long is asked for again."""
        try:
            answer = self.harness.api.request(
                "GET", f"{COLLECTIONS_PATH}/{collection}/items", params={"limit": 1}, timeout=COUNT_TIMEOUT_SECONDS)
        except ServiceError as error:
            if not error.is_transient and error.status not in passing_statuses:
                raise
            return False
        job.published_rows = answer.get("numberMatched")
        return True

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
