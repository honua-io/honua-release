"""What a drill does through the installed service: a layer with a file, the reads that compare it, and old credentials."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any

from live_failure_suite.probe_layer import (
    EDIT_CAPABILITIES,
    IMPORT_LIMIT_SECONDS,
    BackgroundJob,
    import_job_path,
    imported_table,
    published_collection,
    start_publishing,
    submit_import,
)
from live_failure_suite.service_api import API_KEYS_PATH, COLLECTIONS_PATH, CONNECTIONS_PATH, ServiceApi, ServiceError
from live_failure_suite.waiting import Clock, Deadline

LAYER_NAME = "restore_drill"
READY_LIMIT_SECONDS = 20 * 60.0
READY_PATH = "/healthz/ready"
SESSION_PATH = "/api/v1/admin/auth/session"
SESSION_COOKIE = "honua_admin_session"
GEOJSON = "application/geo+json"
FEATURE_PAGE = 1000
ATTACHMENT = b"restore drill attachment: these bytes live in object storage\n"
SEED_FEATURES = tuple(
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [longitude, latitude]},
     "properties": {"probe_key": key, "label": label}}
    for key, label, longitude, latitude in (
        ("drill-1", "Honolulu", -157.858, 21.307), ("drill-2", "Maui", -156.331, 20.798),
        ("drill-3", "Hawaii", -155.583, 19.543)))


@dataclass(frozen=True)
class DrillLayer:
    """The drilled layer's addresses; they travel with the database, so a restored server answers at the same ones."""

    collection: str
    attachment_path: str

    @property
    def items_path(self) -> str:
        return f"{COLLECTIONS_PATH}/{self.collection}/items"


def wait_ready(api: ServiceApi, clock: Clock) -> int:
    """Wait until the service says it is ready, and return the status it said so with."""
    statuses = []

    def ready() -> bool:
        try:
            statuses.append(_send(api, READY_PATH, {}).status_code)
        except ServiceError:
            return False
        return statuses[-1] == 200

    Deadline.after(clock, READY_LIMIT_SECONDS).wait_until(ready, (READY_LIMIT_SECONDS, f"{READY_PATH} to answer 200"))
    return statuses[-1]


def create_layer(api: ServiceApi, clock: Clock) -> DrillLayer:
    """Import the seed features, publish them as an editable layer and attach a file to one of them."""
    # A new install registers the connection that imports are stored in when its connections are first listed.
    api.request("GET", CONNECTIONS_PATH)
    seed = json.dumps({"type": "FeatureCollection", "features": SEED_FEATURES})
    imported = BackgroundJob(import_job_path(
        submit_import(api, LAYER_NAME, (f"{LAYER_NAME}.geojson", seed, GEOJSON))))
    _finish(api, imported, clock)
    if imported.status != "Completed":
        raise ServiceError(f"the drill layer import ended {imported.status}")
    published = start_publishing(api, imported_table(imported.state), {
        "layerName": LAYER_NAME, "serviceName": LAYER_NAME, "srid": 4326, "storageMode": "managed",
        "capabilities": EDIT_CAPABILITIES, "supportsAttachments": True})
    _finish(api, published, clock)
    return DrillLayer(published_collection(published), _attach_file(api))


def _finish(api: ServiceApi, job: BackgroundJob, clock: Clock) -> None:
    def is_over() -> bool:
        if not job.is_over:
            job.refresh(api)
        return job.is_over

    Deadline.after(clock, IMPORT_LIMIT_SECONDS).wait_until(is_over, (IMPORT_LIMIT_SECONDS, f"{job.path} to end"))


def _attach_file(api: ServiceApi) -> str:
    service = f"/rest/services/{LAYER_NAME}/FeatureServer"
    layer = f"{service}/{api.request('GET', f'{service}?f=json')['layers'][0]['id']}"
    found = api.request("GET", f"{layer}/query?where=1%3D1&returnIdsOnly=true&f=json")
    feature = f"{layer}/{min(found['objectIds'])}"
    added = api.request("POST", f"{feature}/addAttachment", data={"f": "json"},
                        files={"attachment": ("restore-drill.txt", ATTACHMENT, "text/plain")})
    result = added.get("addAttachmentResult") or {}
    if result.get("success") is not True:
        raise ServiceError("the service did not store the attachment")
    return f"{feature}/attachments/{result['objectId']}"


def read_live_features(api: ServiceApi, layer: DrillLayer) -> tuple[int, str]:
    payload = api.request("GET", f"{layer.items_path}?f=json&limit={FEATURE_PAGE}")
    features = payload.get("features") if isinstance(payload, dict) else None
    if not isinstance(features, list):
        raise ServiceError("the feature query answered without a features list")
    return canonical_features_digest(features)


def canonical_features_digest(features: list[dict[str, Any]]) -> tuple[int, str]:
    if not features:
        raise ServiceError("the layer is empty; no features cannot prove that data was preserved")
    rows = sorted(json.dumps({"geometry": item.get("geometry"), "properties": item.get("properties")},
                             sort_keys=True, separators=(",", ":")) for item in features)
    return len(rows), sha256("\n".join(rows).encode("utf-8"))


def read_attachment(api: ServiceApi, layer: DrillLayer) -> str:
    response = _send(api, layer.attachment_path, {"X-API-Key": api.api_key})
    if response.status_code != 200:
        raise ServiceError(f"the attachment download answered {response.status_code}", response.status_code)
    return sha256(response.content)


def sha256(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _send(api: ServiceApi, path: str, headers: dict[str, str]) -> Any:
    """One read whose status is the answer, so nothing is raised for it."""
    try:
        return api.send("GET", api.origin + path, headers=headers, allow_redirects=False, timeout=30)
    except OSError as error:
        raise ServiceError(f"GET {path} got no answer: {type(error).__name__}") from error


def write_and_read_back(api: ServiceApi, layer: DrillLayer) -> bool:
    """Create a feature, read it back and delete it."""
    feature = {**SEED_FEATURES[0], "properties": {"probe_key": "after-restore", "label": "written after the restore"}}
    created = api.request("POST", layer.items_path, data=json.dumps(feature), headers={"Content-Type": GEOJSON})
    stored = f"{layer.items_path}/{created['id']}"
    answer = api.request("GET", stored)
    api.request("DELETE", stored)
    return (answer.get("properties") or {}).get("probe_key") == "after-restore"


def key_is_accepted(api: ServiceApi) -> bool:
    status = _send(api, API_KEYS_PATH, {"X-API-Key": api.api_key}).status_code
    if status not in (200, 401):
        raise ServiceError(f"the key check answered {status}", status)
    return status == 200


def revoke_key(api: ServiceApi, key_id: str) -> None:
    api.request("POST", f"{API_KEYS_PATH}/{key_id}/revoke")


def session_is_accepted(api: ServiceApi, session: str) -> bool:
    response = _send(api, SESSION_PATH, {"Cookie": f"{SESSION_COOKIE}={session}"})
    if response.status_code != 200:
        raise ServiceError(f"the session check answered {response.status_code}", response.status_code)
    return response.json()["isAuthenticated"] is True
