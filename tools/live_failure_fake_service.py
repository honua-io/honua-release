"""The installed service's HTTP answers for the in-memory install of the live failure suite tests."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any

from tools.live_failure_fakes import ORIGIN, World

OPERATOR_KEY = "operator-key"
CONNECTION = "c1"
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


@dataclass
class Answer:
    status_code: int
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def content(self) -> bytes:
        return b"" if self.body is None else json.dumps(self.body).encode()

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


@dataclass
class Publication:
    """One table on its way to becoming a service's layer; an outcome is set only to bend it."""

    job_id: str
    table: str
    rows: int
    started: float
    outcome: str = "Completed"


class FakeService:
    def __init__(self, world: World) -> None:
        self.world = world
        # The built-in connection exists, and holds the current database password, only once connections are listed.
        self.stored_password: str | None = None
        self.keys = {OPERATOR_KEY: True}
        self.features: dict[str, dict[str, Any]] = {}
        self.tables: dict[str, int] = {}
        self.jobs: dict[str, Job] = {}
        self.services: dict[str, str] = {}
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

    def send(self, method: str, url: str, **options: Any) -> Answer:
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
        return Answer(401, headers={"X-Correlation-ID": request})

    def _route(self, method: str, path: str, options: dict[str, Any]) -> Answer:
        routes = (
            ("GET", r"/api/v1/admin/observability/findings", lambda _: self._inbox()),
            ("POST", r"/api/v1/admin/api-keys", lambda _: self._mint_key()),
            ("POST", r"/api/v1/admin/api-keys/([^/]+)/revoke", lambda found: self._revoke(found[1])),
            ("POST", r"/api/v1/admin/import/upload", lambda _: self._import(options)),
            ("POST", r"/api/v1/admin/import/jobs/([^/]+)/cancel", lambda found: self._cancel(found[1])),
            ("GET", r"/api/v1/admin/import/jobs/([^/]+)", lambda found: self._job(found[1])),
            ("GET", r"/api/v1/admin/jobs/([^/]+)/diagnostics", lambda found: {
                "events": {"items": [self.lost_attempts[found[1]]] if found[1] in self.lost_attempts else []}}),
            ("GET", r"/api/v1/admin/connections", lambda _: self._list_connections()),
        )
        if self.failed_job_reads and method == "GET" and path.startswith("/api/v1/admin/import/jobs/"):
            return self._fail_job_read()
        for verb, pattern, answer in routes:
            if verb == method and (found := re.fullmatch(pattern, path)):
                return Answer(200, {"data": answer(found)})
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
            return Answer(200, {"data": {"tables": [{"schema": "public", "table": name} for name in self.tables]}})
        if (method, path) == ("POST", "layers"):
            return self._publish(options["json"])
        assert method == "DELETE", f"the suite made an unexpected request: {method} {path}"
        return self._delete(path)

    def _publish(self, layer: dict[str, Any]) -> Answer:
        table, rows = layer["table"], self.tables[layer["table"]]
        if rows <= SYNCHRONOUS_PUBLISH_ROWS:
            self.services[layer["serviceName"]] = table
            return Answer(201, {"data": {"storageLayerId": table, "serviceName": layer["serviceName"]}})
        job = Publication(f"publish-{len(self.publications) + 1}", table, rows, self.world.time.now, self.publish_outcome)
        self.publications[job.job_id] = job

        def commit() -> None:
            if job.outcome == "Completed":
                self.services[layer["serviceName"]] = table

        self.world.time.after(PUBLISH_SECONDS, commit)
        url = f"/api/v1/admin/connections/{CONNECTION}/layers/jobs/{job.job_id}"
        return Answer(202, {"data": {"jobId": job.job_id, "statusUrl": url, "rowsTotal": rows, "status": "Queued"}})

    def _publish_status(self, job: Publication) -> str:
        elapsed = self.world.time.now - job.started
        if elapsed < PUBLISH_QUEUED_SECONDS:
            return "Queued"
        return "Processing" if elapsed < PUBLISH_SECONDS else job.outcome

    def _publish_job(self, job_id: str) -> Answer:
        if self.failed_job_reads:
            return self._fail_job_read()
        job = self.publications[job_id]
        status = self._publish_status(job)
        done = status == "Completed"
        layer_id = job.table if done else None
        return Answer(200, {"data": {
            "jobId": job_id, "status": status, "rowsMaterialized": job.rows if done else 0, "rowsTotal": job.rows,
            "storageLayerId": layer_id, "layerId": layer_id,
            "errorMessage": "Layer publish failed." if status == "Failed" else None}})

    def _delete(self, path: str) -> Answer:
        kind, *_, name = path.split("/")
        if self.refuse_removal:
            return Answer(409)
        if kind == "services":
            return Answer(200, {"data": {}}) if self.services.pop(name, None) else Answer(404)
        publishing = any(job.table == name and self._publish_status(job) in ("Queued", "Processing")
                         for job in self.publications.values())
        if publishing or name in self.services.values() or name in self.kept_tables:
            return Answer(409)
        return Answer(204) if self.tables.pop(name, None) else Answer(404)

    def _features(self, method: str, path: str, options: dict[str, Any]) -> Answer:
        found = re.fullmatch(r"/ogc/features/collections/([^/]+)/items(?:/(.+))?", path)
        assert found, f"the suite made an unexpected request: {method} {path}"
        if method == "POST":
            return self._create_feature(json.loads(options["data"]))
        if found[2]:
            feature = self.features.get(found[2])
            return Answer(200, feature) if feature else Answer(404)
        return Answer(200, {"numberMatched": self.tables[found[1]]})

    def _create_feature(self, feature: dict[str, Any]) -> Answer:
        feature_id = str(len(self.features) + 1)
        lost = self.lose_writes_after is not None and self.world.time.now >= self.lose_writes_after
        self.features[feature_id] = {} if lost else {**feature, "id": feature_id}
        return Answer(201, {**feature, "id": feature_id})

    def _mint_key(self) -> dict[str, Any]:
        self.keys["probe-key"] = True
        return {"apiKey": {"id": "probe-key"}, "key": "probe-key"}

    def _revoke(self, key_id: str) -> dict[str, Any]:
        self.keys[key_id] = False
        return {}

    def _import(self, options: dict[str, Any]) -> dict[str, Any]:
        content = options["files"]["file"][1]
        rows = content.read().count(b"\n") - 1 if hasattr(content, "read") else 1
        worker = self.world.tasks[(len(self.jobs) // IMPORTS_PER_TASK) % len(self.world.tasks)].rsplit("/", 1)[-1]
        job_id = f"job-{len(self.jobs) + 1}"
        self.jobs[job_id] = Job(options["data"]["TableName"], rows, worker, self.world.time.now)
        return {"jobId": job_id}

    def _list_connections(self) -> list[dict[str, str]]:
        self.stored_password = self.world.database_password
        return [{"connectionId": CONNECTION, "name": "Imported data"}]

    def _cancel(self, job_id: str) -> dict[str, Any]:
        self.jobs[job_id].outcome = CANCELLED
        return {}

    def _job(self, job_id: str) -> dict[str, Any]:
        job = self.jobs[job_id]
        duration = job.rows / self.rows_per_second if job.rows > 1 else 1
        if job.outcome is None:
            self._advance(job, duration)
        elapsed = (self.world.time.now - job.started) / duration
        return {"status": 1 if job.outcome is None else job.outcome, "instanceId": job.worker,
                "errorCode": job.error_code, "featuresProcessed": int(job.rows * min(elapsed, 1)), "connectionId": None if self.stored_password is None else CONNECTION,
                "schema": "public", "physicalTableName": job.table}

    def _advance(self, job: Job, duration: float) -> None:
        """A stopped task finishes what it can before it is gone; another one starts the rest from the beginning."""
        done_at, gone_at = job.started + duration, self.world.work_ends.get(job.worker, math.inf)
        if self.world.time.now < min(done_at, gone_at):
            return
        if done_at <= gone_at:
            job.outcome = COMPLETED
            self.tables[job.table] = job.rows - (self.lost_rows if job.rows > 1 else 0)
            return
        if self.interrupted_outcome == COMPLETED:
            self._lose_attempt(job)
            job.worker, job.started = f"{99:032x}", gone_at
            return
        job.outcome, job.error_code = self.interrupted_outcome, "import.interrupted"
        if job.outcome == FAILED:
            self.world.find("background-job-failed", evidenceRefs=[f"execution-job:{self._id_of(job)}"])
        if self.leave_partial_table:
            self.tables[job.table] = job.rows // 2

    def _id_of(self, job: Job) -> str:
        return next(job_id for job_id, item in self.jobs.items() if item is job)

    def _lose_attempt(self, job: Job) -> None:
        self.lost_attempts[self._id_of(job)] = {
            "timestamp": self.world.time.utc().isoformat(), "level": "Warning", "phase": "worker-lost",
            "message": "Attempt 1 of 3 lost: the worker stopped heartbeating (no heartbeat for 60 s).",
            "metadata": {"worker.id": job.worker}}
