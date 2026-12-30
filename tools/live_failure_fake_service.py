"""The installed service's HTTP answers for the in-memory install of the live failure suite tests."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
import threading
from typing import Any

from server_answer_shapes import PROTOCOL_PROBLEM, failure, problem
from tools.live_failure_fakes import ORIGIN, World

OPERATOR_KEY = "operator-key"
CONNECTION = "c0000000-0000-4000-8000-000000000001"
PROBE_KEY_ID = "a0000000-0000-4000-8000-000000000001"
COMPLETED = 2
FAILED = 3
CANCELLED = 4
# An import of the tests' usual size keeps its task busy for this long, well past the end of a stopped task.
JOB_SECONDS = 400.0
# One task takes imports until it is full, before another gets any.
IMPORTS_PER_TASK = 2
REQUEST_SECONDS = 0.05
NO_ANSWER = 0
# Above this many rows the server publishes a table in a background job.
SYNCHRONOUS_PUBLISH_ROWS = 10_000
USUAL_IMPORT_ROWS = SYNCHRONOUS_PUBLISH_ROWS + 1
PUBLISH_SECONDS = 200.0
PUBLISH_QUEUED_SECONDS = 5.0
# A cancellation is a request; the task that runs the import takes this long to stop.
CANCEL_SECONDS = 3.0


@dataclass
class Answer:
    status_code: int
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def content(self) -> bytes:
        return b"" if self.body is None else json.dumps(self.body).encode()

    @property
    def text(self) -> str:
        return self.content.decode()

    def json(self) -> Any:
        return self.body


@dataclass
class Job:
    table: str
    rows: int
    worker: str
    started: float
    outcome: int | None = None
    error_code: str | None = None
    cancel_requested: float = math.inf


@dataclass
class Publication:
    """One table on its way to becoming a service's layer; an outcome is set only to bend it."""

    job_id: str
    table: str
    rows: int
    started: float
    outcome: str = "Completed"
    layer_id: int | None = None


def guid(kind: str, number: int) -> str:
    """The server names every key and connection with a GUID."""
    return f"{kind}{number:07x}-0000-4000-8000-000000000001"


def job_name(kind: str, number: int) -> str:
    """Background jobs are named with a GUID without its hyphens."""
    return guid(kind, number).replace("-", "")


def wrapped(data: Any, status: int = 200) -> Answer:
    return Answer(status, {"success": True, "data": data})


def refused(status: int) -> Answer:
    return Answer(status, failure())


def physical_name(table: str) -> str:
    """The name an import gives the table it stores its rows in."""
    return f"imported_{table}"


class FakeService:
    def __init__(self, world: World) -> None:
        self.world = world
        # The built-in connection exists, and holds the current database password, only once connections are listed.
        self.stored_password: str | None = None
        self.keys = {OPERATOR_KEY: True}
        self.minted: dict[str, str] = {}
        self.features: dict[str, dict[str, Any]] = {}
        self.tables: dict[str, int] = {}
        self.jobs: dict[str, Job] = {}
        self.services: dict[str, str] = {}
        # The table each published layer reads, by the layer's id.
        self.collections: dict[int, str] = {}
        self.last_layer = 0
        self.publications: dict[str, Publication] = {}
        self.publish_outcome = "Completed"
        self.failed_job_reads: list[int] = []
        self.kept_tables: set[str] = set()
        self.lose_writes_after: float | None = None
        self.refuse_removal = False
        self.lacks_table_delete = False
        self.source_completeness: dict[str, str] = {}
        self.interrupted_outcome = FAILED
        self.leave_partial_table = False
        self.lost_rows = 0
        self.refusals = 0
        self.liveness = lambda: Answer(200)
        # The jobs a durable runner keeps, whose attempts the diagnostics list.
        self.lost_attempts: dict[str, dict[str, Any]] = {}
        self.rows_per_second = USUAL_IMPORT_ROWS / JOB_SECONDS
        self.upload_sessions: dict[str, dict[str, Any]] = {}
        self.pending_s3_cleanup: set[str] = set()
        self.s3_outage_answer: Answer | None = None
        self.s3_retry_always_fails = False
        self.s3_fault_seen = False
        self.leak_s3_orphan_object = False
        self.leak_s3_multipart_upload = False
        self._lock = threading.Lock()

    def send(self, method: str, url: str, **options: Any) -> Answer:
        with self._lock:
            if not self.world.time.has_listeners:
                self.world.time.advance(REQUEST_SECONDS)
            assert url.startswith(ORIGIN) and options["allow_redirects"] is False and options["timeout"] > 0
            if url == f"{ORIGIN}/healthz/live":
                return self.liveness()
            if not self.world.reachable:
                raise ConnectionError("connection refused")
            if self.world.fault:
                return Answer(500, headers={"X-Honua-Qualification-Fault": self.world.fault})
            if not self.keys.get(options["headers"]["X-API-Key"]):
                return self._refuse(method, url.removeprefix(ORIGIN))
            return self._route(method, url.removeprefix(ORIGIN), options)

    def _refuse(self, method: str, path: str) -> Answer:
        self.refusals += 1
        request = f"00-{self.refusals:032x}-{self.refusals:016x}-02"
        self.world.write_log(**{"@mt": "HTTP {RequestMethod} {RequestPath} responded {StatusCode}", "RequestMethod": method,
                                "RequestPath": path, "StatusCode": 401, "CorrelationId": request})
        return Answer(401, problem(401), headers={"X-Correlation-ID": request})

    def _route(self, method: str, path: str, options: dict[str, Any]) -> Answer:
        routes = (
            ("GET", r"/api/v1/admin/observability/findings", lambda _: Answer(200, self._inbox())),
            ("POST", r"/api/v1/admin/api-keys", lambda _: self._mint_key()),
            ("POST", r"/api/v1/admin/api-keys/([^/]+)/revoke", lambda found: self._revoke(found[1])),
            ("POST", r"/api/v1/admin/import/upload", lambda _: self._import(options)),
            ("POST", r"/api/v1/admin/import/jobs/([^/]+)/cancel", lambda found: self._cancel(found[1])),
            ("GET", r"/api/v1/admin/import/jobs/([^/]+)", lambda found: self._job(found[1])),
            ("GET", r"/api/v1/admin/jobs/([^/]+)/diagnostics", lambda found: self._diagnostics(found[1])),
            ("GET", r"/api/v1/admin/connections", lambda _: self._list_connections()),
            ("POST", r"/api/v1/admin/upload-sessions", lambda _: self._create_upload_session(options)),
            ("PUT", r"/api/v1/admin/upload-sessions/([^/]+)/parts/(\d+)",
             lambda found: self._upload_part(found[1], int(found[2]), options)),
            ("POST", r"/api/v1/admin/upload-sessions/([^/]+)/complete",
             lambda found: self._complete_upload_session(found[1])),
            ("DELETE", r"/api/v1/admin/upload-sessions/([^/]+)",
             lambda found: self._abort_upload_session(found[1])),
        )
        self._sweep_staged_cleanup()
        if self.failed_job_reads and method == "GET" and path.startswith("/api/v1/admin/import/jobs/"):
            return self._fail_job_read()
        for verb, pattern, answer in routes:
            if verb == method and (found := re.fullmatch(pattern, path)):
                return answer(found)
        prefix = f"/api/v1/admin/connections/{CONNECTION}/"
        if path.startswith(prefix):
            return self._use_connection(method, path.removeprefix(prefix), options)
        return self._features(method, path, options)

    def _inbox(self) -> dict[str, Any]:
        """As the server does, with a source that is not set up on this install and the sum of all sources."""
        completeness = {"external_events": "complete", "batch_backends": "notConfigured", **self.source_completeness}
        sources = [{"sourceId": "honua_ops_findings", "completeness": "partial"},
                   *({"sourceId": f"honua_ops_findings.{name}", "completeness": state}
                     for name, state in completeness.items())]
        return {"findings": list(self.world.findings), "evidencePosture": {"status": "unavailable", "sources": sources}}

    def _fail_job_read(self) -> Answer:
        status = self.failed_job_reads.pop(0)
        if status == NO_ANSWER:
            raise ConnectionError("connection reset")
        return Answer(status)

    def _use_connection(self, method: str, path: str, options: dict[str, Any]) -> Answer:
        """Everything but the state of a publish job opens a database connection with the stored password."""
        if method == "GET" and path.startswith("layers/jobs/"):
            return self._publish_job(path.rsplit("/", 1)[-1])
        if self.lacks_table_delete and method == "DELETE" and path.startswith("tables/"):
            # Routing answers this itself: only the catch-all GET route matches the path.
            return Answer(405, headers={"Allow": "GET"})
        if self.stored_password != self.world.database_password:
            return Answer(500)
        if (method, path) == ("GET", "tables"):
            return Answer(200, {"tables": [{"schema": "public", "table": name} for name in self.tables]})
        if (method, path) == ("POST", "layers"):
            return self._publish(options["json"])
        assert method == "DELETE", f"the suite made an unexpected request: {method} {path}"
        return self._delete(path)

    def _publish(self, layer: dict[str, Any]) -> Answer:
        table, name = layer["table"], layer["serviceName"]
        if table in self.services.values() or self._is_publishing(table):
            return refused(409)
        rows = self.tables[table]
        if rows <= SYNCHRONOUS_PUBLISH_ROWS:
            return wrapped({"storageLayerId": self._commit_layer(name, table), "serviceName": name}, 201)
        job = Publication(job_name("b", len(self.publications) + 1), table, rows, self.world.time.now, self.publish_outcome)
        self.publications[job.job_id] = job

        def commit() -> None:
            if job.outcome == "Completed":
                job.layer_id = self._commit_layer(name, table)

        self.world.time.after(PUBLISH_SECONDS, commit)
        url = f"/api/v1/admin/connections/{CONNECTION}/layers/jobs/{job.job_id}"
        return wrapped({"jobId": job.job_id, "statusUrl": url, "rowsTotal": rows, "status": "Queued"}, 202)

    def _commit_layer(self, service: str, table: str) -> int:
        self.services[service] = table
        self.last_layer += 1
        self.collections[self.last_layer] = table
        return self.last_layer

    def _is_publishing(self, table: str) -> bool:
        return any(job.table == table and self._publish_status(job) in ("Queued", "Processing")
                   for job in self.publications.values())

    def _publish_status(self, job: Publication) -> str:
        elapsed = self.world.time.now - job.started
        if elapsed < PUBLISH_QUEUED_SECONDS:
            return "Queued"
        return "Processing" if elapsed < PUBLISH_SECONDS else job.outcome

    def _publish_job(self, job_id: str) -> Answer:
        if self.failed_job_reads:
            return self._fail_job_read()
        job = self.publications.get(job_id)
        if job is None:
            return refused(404)
        status = self._publish_status(job)
        done = status == "Completed"
        layer_id = job.layer_id if done else None
        return wrapped({
            "jobId": job_id, "status": status, "rowsMaterialized": job.rows if done else 0, "rowsTotal": job.rows,
            "storageLayerId": layer_id, "layerId": layer_id,
            "errorMessage": "Layer publish failed." if status == "Failed" else None})

    def _delete(self, path: str) -> Answer:
        kind, *_, name = path.split("/")
        if self.refuse_removal:
            return refused(409)
        if kind == "services":
            return self._delete_service(name)
        if self._is_publishing(name) or name in self.services.values() or name in self.kept_tables:
            return refused(409)
        return wrapped({}) if self.tables.pop(name, None) else refused(404)

    def _delete_service(self, name: str) -> Answer:
        table = self.services.pop(name, None)
        self.collections = {layer: read for layer, read in self.collections.items() if read != table}
        return wrapped({}) if table else refused(404)

    def table_of(self, path: str) -> str:
        """The table behind a collection's path."""
        return self.collections.get(int(path.removeprefix("/ogc/features/collections/").split("/")[0]), "")

    def _features(self, method: str, path: str, options: dict[str, Any]) -> Answer:
        found = re.fullmatch(r"/ogc/features/collections/([^/]+)/items(?:/(.+))?", path)
        assert found, f"the suite made an unexpected request: {method} {path}"
        self.world.note_request()
        if int(found[1]) not in self.collections:
            return Answer(404, problem(404, kind=PROTOCOL_PROBLEM))
        if method == "POST":
            return self._create_feature(json.loads(options["data"]))
        if found[2]:
            feature = self.features.get(found[2])
            return Answer(200, feature) if feature else Answer(404, problem(404, kind=PROTOCOL_PROBLEM))
        return Answer(200, {"numberMatched": self.tables[self.collections[int(found[1])]]})

    def _create_feature(self, feature: dict[str, Any]) -> Answer:
        feature_id = len(self.features) + 1
        lost = self.lose_writes_after is not None and self.world.time.now >= self.lose_writes_after
        self.features[str(feature_id)] = {} if lost else {**feature, "id": feature_id}
        return Answer(201, {**feature, "id": feature_id})

    def _mint_key(self) -> Answer:
        self.keys["probe-key"] = True
        self.minted[PROBE_KEY_ID] = "probe-key"
        return wrapped({"apiKey": {"id": PROBE_KEY_ID}, "key": "probe-key"}, 201)

    def _revoke(self, key_id: str) -> Answer:
        if key_id not in self.minted:
            return refused(404)
        self.keys[self.minted[key_id]] = False
        return wrapped({"id": key_id, "status": "revoked"})

    def _import(self, options: dict[str, Any]) -> Answer:
        content = options["files"]["file"][1]
        rows = content.read().count(b"\n") - 1 if hasattr(content, "read") else 1
        worker = self.world.tasks[(len(self.jobs) // IMPORTS_PER_TASK) % len(self.world.tasks)].rsplit("/", 1)[-1]
        job_id = job_name("f", len(self.jobs) + 1)
        self.jobs[job_id] = Job(options["data"]["TableName"], rows, worker, self.world.time.now)
        url = f"/api/v1/admin/import/jobs/{job_id}"
        return Answer(202, {"jobId": job_id, "statusUrl": url, "cancelUrl": f"{url}/cancel"})

    def _list_connections(self) -> Answer:
        self.stored_password = self.world.database_password
        return wrapped([{"connectionId": CONNECTION, "name": "Imported data"}])

    def _diagnostics(self, job_id: str) -> Answer:
        lost = self.lost_attempts.get(job_id)
        return Answer(200, {"events": {"items": [lost] if lost else []}})

    def _cancel(self, job_id: str) -> Answer:
        job = self.jobs.get(job_id)
        if job is None:
            return Answer(404, problem(404))
        self._advance(job)
        if job.outcome is not None:
            return Answer(409, problem(409))
        job.cancel_requested = min(job.cancel_requested, self.world.time.now)
        return Answer(200, {"jobId": job_id, "message": "Import job cancellation requested"})

    def _job(self, job_id: str) -> Answer:
        job = self.jobs.get(job_id)
        if job is None:
            return Answer(404, problem(404))
        self._advance(job)
        elapsed = (self.world.time.now - job.started) / self._duration(job)
        stored = job.outcome == COMPLETED
        known = {
            "status": 1 if job.outcome is None else job.outcome, "instanceId": job.worker, "errorCode": job.error_code,
            "featuresProcessed": int(job.rows * min(elapsed, 1)), "schema": "public" if stored else None,
            "connectionId": CONNECTION if stored and self.stored_password is not None else None,
            "physicalTableName": physical_name(job.table) if stored else None}
        return Answer(200, {name: value for name, value in known.items() if value is not None})

    def _duration(self, job: Job) -> float:
        return job.rows / self.rows_per_second if job.rows > 1 else 1

    def _advance(self, job: Job) -> None:
        """A stopped task finishes what it can before it is gone; another one starts the rest from the beginning."""
        if job.outcome is not None:
            return
        done_at, gone_at = job.started + self._duration(job), self.world.work_ends.get(job.worker, math.inf)
        cancelled_at = job.cancel_requested + CANCEL_SECONDS
        if self.world.time.now < min(done_at, gone_at, cancelled_at):
            return
        if cancelled_at < min(done_at, gone_at):
            job.outcome = CANCELLED
            return
        if done_at <= gone_at:
            job.outcome = COMPLETED
            self.tables[physical_name(job.table)] = job.rows - (self.lost_rows if job.rows > 1 else 0)
            return
        if self.interrupted_outcome == COMPLETED:
            self._lose_attempt(job)
            job.worker, job.started = f"{99:032x}", gone_at
            return
        job.outcome, job.error_code = self.interrupted_outcome, "import.interrupted"
        if job.outcome == FAILED:
            self.world.find("background-job-failed", evidenceRefs=[f"execution-job:{self._id_of(job)}"])
        if self.leave_partial_table:
            self.tables[physical_name(job.table)] = job.rows // 2

    def _id_of(self, job: Job) -> str:
        return next(job_id for job_id, item in self.jobs.items() if item is job)

    def _lose_attempt(self, job: Job) -> None:
        self.lost_attempts[self._id_of(job)] = {
            "timestamp": self.world.time.utc().isoformat(), "level": "Warning", "phase": "worker-lost",
            "message": "Attempt 1 of 3 lost: the worker stopped heartbeating (no heartbeat for 60 s).",
            "metadata": {"worker.id": job.worker}}

    def _create_upload_session(self, options: dict[str, Any]) -> Answer:
        session_id = guid("d", len(self.upload_sessions) + 1)
        self.upload_sessions[session_id] = {"sessionId": session_id, "state": "Uploading", "parts": []}
        return Answer(201, {"sessionId": session_id, "state": "Uploading"})

    def _upload_part(self, session_id: str, part_number: int, options: dict[str, Any]) -> Answer:
        session = self.upload_sessions.get(session_id)
        if session is None:
            return Answer(404, problem(404))
        if self.world.s3_denied:
            self.s3_fault_seen = True
        if self.world.s3_denied or (self.s3_retry_always_fails and self.s3_fault_seen):
            self.world.write_log(**{
                "@l": "Warning",
                "@mt": "Staged upload storage failed for session {SessionId}: {FailureType} (status {StatusCode}).",
                "SessionId": session_id,
                "FailureType": "AccessDenied",
                "StatusCode": 403,
                "EventId": {"Id": 5660},
            })
            if self.s3_outage_answer is not None:
                return self.s3_outage_answer
            return Answer(
                503,
                {"title": "Upload storage unavailable", "code": "upload.storage_unavailable",
                 "detail": "Staged upload storage is unavailable."},
                {"Retry-After": "5"},
            )
        key = f"staged-uploads/{session_id.replace('-', '')}/part-{part_number}"
        self.world.s3_objects[key] = options.get("data", b"")
        session["parts"].append(part_number)
        return Answer(200, {"partNumber": part_number})

    def _complete_upload_session(self, session_id: str) -> Answer:
        session = self.upload_sessions.get(session_id)
        if session is None:
            return Answer(404, problem(404))
        if self.world.s3_denied or (self.s3_retry_always_fails and self.s3_fault_seen):
            return Answer(503, {"code": "upload.storage_unavailable"}, {"Retry-After": "5"})
        prefix = f"staged-uploads/{session_id.replace('-', '')}/"
        self.world.s3_objects[f"{prefix}content-1"] = b"assembled"
        if self.leak_s3_multipart_upload:
            self.world.s3_multipart_uploads[f"{prefix}content-1"] = "upload-leaked-1"
        session["state"] = "Completed"
        self.pending_s3_cleanup.add(session_id)
        self._sweep_staged_cleanup()
        return Answer(200, {"sessionId": session_id, "state": "Completed"})

    def _abort_upload_session(self, session_id: str) -> Answer:
        session = self.upload_sessions.get(session_id)
        if session is None:
            return Answer(404, problem(404))
        if session["state"] == "Completed":
            return Answer(409, problem(409))
        session["state"] = "Aborted"
        self.pending_s3_cleanup.add(session_id)
        self._sweep_staged_cleanup()
        return Answer(204)

    def _sweep_staged_cleanup(self) -> None:
        if self.world.s3_denied or not self.pending_s3_cleanup:
            return
        for session_id in list(self.pending_s3_cleanup):
            prefix = f"staged-uploads/{session_id.replace('-', '')}/"
            completed = self.upload_sessions.get(session_id, {}).get("state") == "Completed"
            if not self.leak_s3_orphan_object:
                for key in [item for item in self.world.s3_objects if item.startswith(prefix)]:
                    if not (completed and key.removeprefix(prefix).startswith("content")):
                        del self.world.s3_objects[key]
            if not self.leak_s3_multipart_upload:
                for key in [item for item in self.world.s3_multipart_uploads if item.startswith(prefix)]:
                    del self.world.s3_multipart_uploads[key]
            self.pending_s3_cleanup.discard(session_id)
