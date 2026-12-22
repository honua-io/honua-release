"""A layer of its own on the test install, for the write-then-verify probe and for import jobs."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any
from urllib.parse import quote

from .assertions import ProbeTransport
from .service_api import (
    COLLECTIONS_PATH,
    CONNECTIONS_PATH,
    IMPORT_JOBS_PATH,
    IMPORT_UPLOAD_PATH,
    UPLOAD_TIMEOUT_SECONDS,
    ServiceApi,
    ServiceError,
)
from .waiting import Deadline

# The import service reports a job's status as this number or its name.
JOB_STATUSES = ("Queued", "Processing", "Completed", "Failed", "Cancelled")
CREATED = 201
TERMINAL_JOB_STATUSES = frozenset({"Completed", "Failed", "Cancelled"})
IMPORT_LIMIT_SECONDS = 300.0
PROBE_LOCATION = {"type": "Point", "coordinates": [-157.8583, 21.3069]}
# Plain words, so that the import types both columns as text.
SEED_PROPERTIES = {"probe_id": "seed", "written_at": "seed"}
EDIT_CAPABILITIES = ["Query", "Create", "Update", "Delete"]


@dataclass(frozen=True)
class ImportedTable:
    connection_id: str
    schema: str
    table: str

    @property
    def path(self) -> str:
        return f"{CONNECTIONS_PATH}/{self.connection_id}/tables/{quote(self.schema)}/{quote(self.table)}"


def job_status(job: dict[str, Any]) -> str:
    status = job.get("status")
    if isinstance(status, int) and not isinstance(status, bool) and 0 <= status < len(JOB_STATUSES):
        return JOB_STATUSES[status]
    if status in JOB_STATUSES:
        return str(status)
    raise ServiceError(f"import job reports an unknown status {status!r}")


def submit_import(api: ServiceApi, table: str, upload: tuple[str, Any, str]) -> str:
    """Queue a background import of one (name, content, media type) upload and return its job id."""
    accepted = api.request(
        "POST", IMPORT_UPLOAD_PATH, timeout=UPLOAD_TIMEOUT_SECONDS, files={"file": upload},
        data={"TableName": table, "TargetSchema": "public", "SourceSrid": "4326", "TargetSrid": "4326",
              "LoadMode": "CreateOnly", "ForceBackground": "true", "TrackProgress": "true"})
    if not accepted.get("jobId"):
        raise ServiceError("the import was not queued as a background job")
    return str(accepted["jobId"])


def read_job(api: ServiceApi, job_id: str) -> dict[str, Any]:
    return api.request("GET", f"{IMPORT_JOBS_PATH}/{quote(job_id)}")


def imported_table(job: dict[str, Any]) -> ImportedTable:
    """Where a completed import stored its rows; the server names the place only once the job is complete."""
    place = [job.get(name) for name in ("connectionId", "schema", "physicalTableName")]
    if not all(isinstance(part, str) and part for part in place):
        raise ServiceError("the completed import job does not say where its table is")
    return ImportedTable(*place)


def publish_table(api: ServiceApi, table: ImportedTable, layer: dict[str, Any]) -> str:
    """Publish the table and return the id its OGC API Features collection goes by."""
    published = api.request(
        "POST", f"{CONNECTIONS_PATH}/{table.connection_id}/layers",
        json={"schema": table.schema, "table": table.table, **layer})
    if not published.get("storageLayerId"):
        raise ServiceError("the published layer has no storage layer id")
    return str(published["storageLayerId"])


class ProbeLayer:
    def __init__(self, api: ServiceApi, name: str) -> None:
        self._api = api
        self._name = name
        self._feature_ids: dict[str, str] = {}
        self._table: ImportedTable | None = None
        self._collection = ""

    def create(self, deadline: Deadline) -> None:
        seed = {"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": PROBE_LOCATION, "properties": SEED_PROPERTIES}]}
        # A new install registers the connection that imports are stored in when its connections are first listed.
        self._api.request("GET", CONNECTIONS_PATH)
        job_id = submit_import(
            self._api, self._name, (f"{self._name}.geojson", json.dumps(seed), "application/geo+json"))
        job: dict[str, Any] = {}

        def finished() -> bool:
            job.update(read_job(self._api, job_id))
            return job_status(job) in TERMINAL_JOB_STATUSES

        deadline.wait_until(finished, (IMPORT_LIMIT_SECONDS, "the probe table import"))
        if job_status(job) != "Completed":
            raise ServiceError(f"the probe table import ended {job_status(job)}")
        self._table = imported_table(job)
        self._collection = publish_table(self._api, self._table, {
            "layerName": self._name, "serviceName": self._name, "srid": 4326,
            "storageMode": "managed", "capabilities": EDIT_CAPABILITIES})

    def transport(self) -> ProbeTransport:
        return ProbeTransport(self._write, self._read)

    def remove(self) -> None:
        """Delete the service first: a table that a layer still reads cannot be dropped."""
        if self._table is None:
            return
        self._api.request("DELETE", f"{CONNECTIONS_PATH}/{self._table.connection_id}/services/{quote(self._name)}")
        self._api.request("DELETE", self._table.path)
        self._table = None

    def _items(self) -> str:
        return f"{COLLECTIONS_PATH}/{self._collection}/items"

    def _write(self, record_id: str, record: dict[str, Any]) -> None:
        feature = {"type": "Feature", "geometry": PROBE_LOCATION,
                   "properties": {"probe_id": record["probeId"], "written_at": record["writtenAt"]}}
        created = self._api.request(
            "POST", self._items(), data=json.dumps(feature), headers={"Content-Type": "application/geo+json"})
        feature_id = str(created.get("id") or "")
        if not feature_id:
            raise ServiceError("the service accepted a probe write without naming the feature", CREATED)
        self._feature_ids[record_id] = feature_id

    def _read(self, record_id: str) -> dict[str, Any] | None:
        try:
            feature = self._api.request("GET", f"{self._items()}/{quote(self._feature_ids[record_id])}")
        except ServiceError as error:
            if error.status == 404:
                return None
            raise
        properties = feature.get("properties") or {}
        return {"probeId": properties.get("probe_id"), "writtenAt": properties.get("written_at")}
