"""A layer of its own on the test install, for the write-then-verify probe and for import jobs."""

from __future__ import annotations

from dataclasses import dataclass, field
from http import HTTPStatus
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
    NOT_FOUND,
    ServiceError,
)
from .waiting import Deadline

# A background job reports its status as this number or its name.
JOB_STATUSES = ("Queued", "Processing", "Completed", "Failed", "Cancelled")
CREATED = 201
TERMINAL_JOB_STATUSES = frozenset({"Completed", "Failed", "Cancelled"})
IMPORT_LIMIT_SECONDS = 300.0
PROBE_LOCATION = {"type": "Point", "coordinates": [-157.8583, 21.3069]}
# Plain words, so that the import types both columns as text.
SEED_PROPERTIES = {"probe_id": "seed", "written_at": "seed"}
EDIT_CAPABILITIES = ["Query", "Create", "Update", "Delete"]
FEATURE_HEADERS = {"Content-Type": "application/geo+json"}
PAGE_FEATURES = 1000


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
    raise ServiceError(f"the job reports an unknown status {status!r}")


@dataclass
class BackgroundJob:
    """Work the server finishes on its own, with the last state it was seen in."""

    path: str
    state: dict[str, Any] = field(default_factory=dict)

    @property
    def status(self) -> str:
        return job_status(self.state) if self.state else ""

    @property
    def is_over(self) -> bool:
        return self.status in TERMINAL_JOB_STATUSES

    def refresh(self, api: ServiceApi) -> None:
        """Keeps the last state when the service cannot answer; the caller's time limit decides how long that may last."""
        try:
            self.state = api.request("GET", self.path)
        except ServiceError as error:
            if not error.is_transient:
                raise


def submit_import(api: ServiceApi, table: str, upload: tuple[str, Any, str]) -> str:
    """Queue a background import of one (name, content, media type) upload and return its job id."""
    accepted = api.request(
        "POST", IMPORT_UPLOAD_PATH, timeout=UPLOAD_TIMEOUT_SECONDS, files={"file": upload},
        data={"TableName": table, "TargetSchema": "public", "SourceSrid": "4326", "TargetSrid": "4326",
              "LoadMode": "CreateOnly", "ForceBackground": "true", "TrackProgress": "true"})
    if not accepted.get("jobId"):
        raise ServiceError("the import was not queued as a background job")
    return str(accepted["jobId"])


def import_job_path(job_id: str) -> str:
    return f"{IMPORT_JOBS_PATH}/{quote(job_id)}"


def imported_table(job: dict[str, Any]) -> ImportedTable:
    """Where a completed import stored its rows; the server names the place only once the job is complete."""
    place = [job.get(name) for name in ("connectionId", "schema", "physicalTableName")]
    if not all(isinstance(part, str) and part for part in place):
        raise ServiceError("the completed import job does not say where its table is")
    return ImportedTable(*place)


def drop_table(api: ServiceApi, table: ImportedTable) -> None:
    try:
        api.request("DELETE", table.path)
    except ServiceError as error:
        if error.status != HTTPStatus.METHOD_NOT_ALLOWED:
            raise
        raise ServiceError("the server image has no route to delete imported tables, so "
                           f"{table.schema}.{table.table} was left behind", error.status) from error


def start_publishing(api: ServiceApi, table: ImportedTable, layer: dict[str, Any]) -> BackgroundJob:
    """Publish the table. The server does so at once for a small table and queues a job for a large one."""
    path = f"{CONNECTIONS_PATH}/{table.connection_id}/layers"
    answer = api.request("POST", path, json={"schema": table.schema, "table": table.table, **layer})
    if answer.get("jobId"):
        return BackgroundJob(f"{path}/jobs/{quote(str(answer['jobId']))}", answer)
    return BackgroundJob(path, {**answer, "status": "Completed"})


def published_collection(publication: BackgroundJob) -> str:
    """The id the published layer's OGC API Features collection goes by."""
    if publication.status != "Completed":
        reason = publication.state.get("errorMessage") or "no reason given"
        raise ServiceError(f"publishing the table ended {publication.status}: {reason}")
    if not publication.state.get("storageLayerId"):
        raise ServiceError("the published layer has no storage layer id")
    return str(publication.state["storageLayerId"])


def collection_features(api: ServiceApi, collection: str) -> list[dict[str, Any]]:
    """Every feature of a collection, read page by page."""
    features: list[dict[str, Any]] = []
    while True:
        page = api.request("GET", f"{COLLECTIONS_PATH}/{collection}/items",
                           params={"limit": PAGE_FEATURES, "offset": len(features)}).get("features") or []
        if not page:
            return features
        features += page


def _probe_feature(probe_id: str, written_at: str) -> str:
    return json.dumps({"type": "Feature", "geometry": PROBE_LOCATION,
                       "properties": {"probe_id": probe_id, "written_at": written_at}})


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
        job = BackgroundJob(import_job_path(submit_import(
            self._api, self._name, (f"{self._name}.geojson", json.dumps(seed), "application/geo+json"))))

        def finished() -> bool:
            job.refresh(self._api)
            return job.is_over

        deadline.wait_until(finished, (IMPORT_LIMIT_SECONDS, "the probe table import"))
        if job.status != "Completed":
            raise ServiceError(f"the probe table import ended {job.status}")
        self._table = imported_table(job.state)
        self._collection = published_collection(start_publishing(self._api, self._table, {
            "layerName": self._name, "serviceName": self._name, "srid": 4326,
            "storageMode": "managed", "capabilities": EDIT_CAPABILITIES}))

    def transport(self) -> ProbeTransport:
        return ProbeTransport(self._write, self._read)

    def remove(self) -> None:
        """Delete the service first: a table that a layer still reads cannot be dropped."""
        if self._table is None:
            return
        # The server refreshes the password stored in its built-in connection only when connections are listed,
        # so after a password change every delete through that connection is refused until then.
        self._api.request("GET", CONNECTIONS_PATH)
        self._api.request("DELETE", f"{CONNECTIONS_PATH}/{self._table.connection_id}/services/{quote(self._name)}")
        drop_table(self._api, self._table)
        self._table = None

    def _items(self) -> str:
        return f"{COLLECTIONS_PATH}/{self._collection}/items"

    def read_items(self) -> dict[str, Any]:
        """Read one page from the probe collection to exercise serving read paths."""
        return self._api.request("GET", self._items(), params={"limit": 1})

    def write_load_feature(self, probe_id: str, written_at: str) -> str:
        """Write one feature into the probe collection and return its assigned feature id."""
        return self._create_feature(probe_id, written_at)

    def read_feature(self, feature_id: str) -> dict[str, Any] | None:
        """Read one feature back by id, returning None when the service reports 404."""
        try:
            feature = self._api.request("GET", f"{self._items()}/{quote(feature_id)}")
        except ServiceError as error:
            if error.status == NOT_FOUND:
                return None
            raise
        properties = feature.get("properties") or {}
        return {"probeId": properties.get("probe_id"), "writtenAt": properties.get("written_at")}

    def replace_feature(self, feature_id: str, probe_id: str, written_at: str) -> None:
        self._api.request("PUT", f"{self._items()}/{quote(feature_id)}", data=_probe_feature(probe_id, written_at),
                          headers=FEATURE_HEADERS)

    def stored_features(self) -> list[tuple[str, str]]:
        """The probe id and time of every feature in the collection."""
        return [(str(item["properties"]["probe_id"]), str(item["properties"]["written_at"]))
                for item in collection_features(self._api, self._collection)]

    def _create_feature(self, probe_id: str, written_at: str) -> str:
        created = self._api.request(
            "POST", self._items(), data=_probe_feature(probe_id, written_at), headers=FEATURE_HEADERS)
        feature_id = str(created.get("id") or "")
        if not feature_id:
            raise ServiceError("the service accepted a probe write without naming the feature", CREATED)
        return feature_id

    def _write(self, record_id: str, record: dict[str, Any]) -> None:
        self._feature_ids[record_id] = self._create_feature(record["probeId"], record["writtenAt"])

    def _read(self, record_id: str) -> dict[str, Any] | None:
        return self.read_feature(self._feature_ids[record_id])
