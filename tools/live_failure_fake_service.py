"""The installed service's HTTP answers for the in-memory install of the live failure suite tests."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any

from tools.live_failure_fakes import ORIGIN, World

OPERATOR_KEY = "operator-key"
CONNECTION = "c1"
FAILED = 3
CANCELLED = 4
JOB_SECONDS = 100.0
# One task takes imports until it is full, before another gets any.
IMPORTS_PER_TASK = 2
REQUEST_SECONDS = 0.05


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


class FakeService:
    def __init__(self, world: World) -> None:
        self.world = world
        self.connections_listed = False
        self.keys = {OPERATOR_KEY: True}
        self.features: dict[str, dict[str, Any]] = {}
        self.tables: dict[str, int] = {}
        self.jobs: dict[str, Job] = {}
        self.lose_writes_after: float | None = None
        self.refuse_removal = False
        self.interrupted_outcome = FAILED
        self.leave_partial_table = False

    def send(self, method: str, url: str, **options: Any) -> Answer:
        self.world.time.advance(REQUEST_SECONDS)
        assert url.startswith(ORIGIN) and options["allow_redirects"] is False and options["timeout"] > 0
        if not self.world.reachable:
            raise ConnectionError("connection refused")
        if self.world.fault:
            return Answer(500, headers={"X-Honua-Qualification-Fault": self.world.fault})
        if not self.keys.get(options["headers"]["X-API-Key"]):
            return Answer(401)
        return self._route(method, url.removeprefix(ORIGIN), options)

    def _route(self, method: str, path: str, options: dict[str, Any]) -> Answer:
        routes = (
            ("GET", r"/api/v1/admin/observability/findings", lambda _: {"findings": list(self.world.findings)}),
            ("POST", r"/api/v1/admin/api-keys", lambda _: self._mint_key()),
            ("POST", r"/api/v1/admin/api-keys/([^/]+)/revoke", lambda found: self._revoke(found[1])),
            ("POST", r"/api/v1/admin/import/upload", lambda _: self._import(options)),
            ("POST", r"/api/v1/admin/import/jobs/([^/]+)/cancel", lambda found: self._cancel(found[1])),
            ("GET", r"/api/v1/admin/import/jobs/([^/]+)", lambda found: self._job(found[1])),
            ("GET", r"/api/v1/admin/connections", lambda _: self._list_connections()),
            ("GET", rf"/api/v1/admin/connections/{CONNECTION}/tables",
             lambda _: {"tables": [{"schema": "public", "table": name} for name in self.tables]}),
            ("POST", rf"/api/v1/admin/connections/{CONNECTION}/layers",
             lambda _: {"storageLayerId": options["json"]["table"]}),
        )
        for verb, pattern, answer in routes:
            if verb == method and (found := re.fullmatch(pattern, path)):
                return Answer(200, {"data": answer(found)})
        if method == "DELETE" and path.startswith(f"/api/v1/admin/connections/{CONNECTION}/"):
            self.tables.pop(path.rsplit("/", 1)[-1], None)
            return Answer(409 if self.refuse_removal else 204)
        return self._features(method, path, options)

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
        self.connections_listed = True
        return [{"connectionId": CONNECTION, "name": "Imported data"}]

    def _cancel(self, job_id: str) -> dict[str, Any]:
        self.jobs[job_id].outcome = CANCELLED
        return {}

    def _job(self, job_id: str) -> dict[str, Any]:
        job = self.jobs[job_id]
        elapsed = (self.world.time.now - job.started) / (JOB_SECONDS if job.rows > 1 else 1)
        alive = any(task.endswith(job.worker) for task in self.world.tasks)
        if job.outcome is None and not alive:
            job.outcome = self.interrupted_outcome
            job.worker = "another-worker"
            if job.outcome == FAILED:
                self.world.find("background-job-failed")
            if job.outcome == 2 or self.leave_partial_table:
                self.tables[job.table] = job.rows if job.outcome == 2 else job.rows // 2
        elif job.outcome is None and elapsed >= 1:
            job.outcome = 2
            self.tables[job.table] = job.rows
        return {"status": 1 if job.outcome is None else job.outcome, "instanceId": job.worker,
                "featuresProcessed": int(job.rows * min(elapsed, 1)), "connectionId": CONNECTION if self.connections_listed else None,
                "schema": "public", "physicalTableName": job.table}
