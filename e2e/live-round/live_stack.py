"""HTTP access to one installed Honua stack, and the layers a live round creates and removes on it."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
import json
from pathlib import Path
import sys

import requests

sys.path.append(str(Path(__file__).resolve().parents[2] / "tools"))
from agent_key import API_KEYS, KeyRequest, issue_key, mcp_path  # noqa: E402

TIMEOUT_SECONDS = 120
EDITING = ["Query", "Create", "Update", "Delete", "Editing"]
KEY_LIFETIME_SECONDS = 6 * 3600
OGC_CRS = "http://www.opengis.net/def/crs/EPSG/0/{}"


class StackClient:
    """Requests to one stack, authenticated with the round's admin key unless a call says otherwise."""

    def __init__(self, base_url: str, api_key: str, user_agent: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent

    def url(self, path: str) -> str:
        return self.base_url + path

    def request(self, method: str, path: str, *, key: str | None = None, **kwargs) -> requests.Response:
        headers = dict(kwargs.pop("headers", None) or {})
        headers.setdefault("X-API-Key", self.api_key if key is None else key)
        return self.session.request(method, self.url(path), headers=headers, timeout=TIMEOUT_SECONDS, **kwargs)

    def get(self, path: str, **kwargs) -> requests.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> requests.Response:
        return self.request("POST", path, **kwargs)

    def mcp(self, agent_key: str, message: dict, headers: dict) -> requests.Response:
        return self.post(mcp_path(agent_key), key=agent_key, headers=headers, json=message)

    def json(self, method: str, path: str, **kwargs) -> dict:
        response = self.request(method, path, **kwargs)
        assert response.ok, f"{method} {path} -> {response.status_code}: {response.text[:400]}"
        return response.json()

    def admin_data(self, method: str, path: str, **kwargs):
        return self.json(method, "/api/v1/admin" + path, **kwargs)["data"]


@dataclass(frozen=True)
class PublishedLayer:
    """A layer this round published: its catalog id, service, index inside the service and WFS type name."""
    catalog_id: int
    service: str
    index: int
    table: str
    native_srid: int

    @property
    def feature_server(self) -> str:
        return f"/rest/services/{self.service}/FeatureServer/{self.index}"

    @property
    def ogc_items(self) -> str:
        return f"/ogc/features/collections/{self.catalog_id}/items"

    @property
    def odata_features(self) -> str:
        return f"/odata/Layers({self.catalog_id})/Features"

    @property
    def temporal(self) -> str:
        return f"/api/v1/temporal/services/{self.service}/layers/{self.index}"

    @property
    def wfs_type(self) -> str:
        return f"{self.service}:{self.table}"


@dataclass(frozen=True)
class PublishRequest:
    """One table to publish: which service it joins and how it is stored."""
    service: str
    layer_name: str
    geometry_type: str
    storage_mode: str = "managed"
    options: dict = field(default_factory=dict)


class RoundResources:
    """Creates the round's tables, layers, services and keys, and removes every one of them at the end."""

    def __init__(self, stack: StackClient, prefix: str):
        self.stack = stack
        self.prefix = prefix
        self.connection_id = self._managed_connection()
        self.tables: list[tuple[str, str]] = []
        self.layers: list[int] = []
        self.services: list[str] = []
        self.keys: list[str] = []

    def _managed_connection(self) -> str:
        connections = self.stack.admin_data("GET", "/connections")
        managed = [item for item in connections if item.get("storageType") == "managed" and item.get("isActive")]
        assert managed, "the stack has no active managed connection to import into"
        return managed[0]["connectionId"]

    def name(self, suffix: str) -> str:
        return f"{self.prefix}_{suffix}"

    def import_geojson(self, suffix: str, collection: dict) -> dict:
        files = {"File": (f"{suffix}.geojson", json.dumps(collection), "application/geo+json")}
        report = self.stack.json("POST", "/api/v1/admin/import/upload", files=files,
                                 data={"TableName": self.name(suffix)})
        if report.get("physicalTableName"):
            schema = report.get("schema") or "honua_data"
            self.tables.append((schema, report["physicalTableName"]))
        assert report.get("success") and report.get("failedFeatureCount") == 0, report
        return report

    def publish(self, imported: dict, request: PublishRequest) -> PublishedLayer:
        table = imported["physicalTableName"]
        fields = ["id"] + [column["name"] for column in imported["typedColumns"]]
        body = {"schema": imported["schema"], "table": table, "layerName": request.layer_name,
                "serviceName": request.service, "geometryColumn": "geometry",
                "geometryType": request.geometry_type, "srid": imported["storedSrid"], "primaryKey": "id",
                "fields": fields, "enabled": True, "storageMode": request.storage_mode, **request.options}
        data = self.stack.admin_data("POST", f"/connections/{self.connection_id}/layers", json=body)
        self.layers.append(data["storageLayerId"])
        if request.service not in self.services:
            self.services.append(request.service)
        return PublishedLayer(data["storageLayerId"], request.service, data["serviceLayerIndex"],
                              request.layer_name, imported["storedSrid"])

    def create_key(self, suffix: str, permissions: Iterable[str]) -> tuple[str, str]:
        def create(body: dict) -> dict:
            created = self.stack.json("POST", API_KEYS, json=body)["data"]
            self.keys.append(created["apiKey"]["id"])
            return created
        issued = issue_key(create, KeyRequest(self.name(suffix), tuple(permissions), KEY_LIFETIME_SECONDS))
        return issued.id, issued.secret

    def revoke_key(self, key_id: str) -> int:
        return self.stack.request("POST", f"/api/v1/admin/api-keys/{key_id}/revoke").status_code

    def remove_all(self) -> list[str]:
        """Delete everything this round made; returns what could not be removed."""
        leftovers = []
        base = f"/api/v1/admin/connections/{self.connection_id}"
        for key_id in self.keys:
            leftovers += self._attempt(f"key {key_id}", lambda: self.revoke_key(key_id), (200, 204))
        for layer in reversed(self.layers):
            leftovers += self._delete(f"{base}/layers/{layer}", f"layer {layer}")
        for service in self.services:
            leftovers += self._delete(f"{base}/services/{service}", f"service {service}")
        for schema, table in self.tables:
            leftovers += self._delete(f"{base}/tables/{schema}/{table}", f"table {schema}.{table}")
        return leftovers

    def _delete(self, path: str, label: str) -> list[str]:
        return self._attempt(label, lambda: self.stack.request("DELETE", path).status_code, (200, 204, 404))

    @staticmethod
    def _attempt(label: str, action, accepted: tuple[int, ...]) -> list[str]:
        try:
            status = action()
        except requests.RequestException as error:
            return [f"{label}: {error.__class__.__name__}"]
        return [] if status in accepted else [f"{label}: {status}"]
