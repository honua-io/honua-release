from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from live_stack import RoundResources  # noqa: E402


class _StubStack:
    def __init__(self, import_reports: list[dict], delete_statuses: dict[str, int] | None = None):
        self.import_reports = list(import_reports)
        self.delete_statuses = dict(delete_statuses or {})
        self.requests: list[tuple[str, str]] = []

    def admin_data(self, method: str, path: str, **_kwargs):
        self.requests.append((method, "/api/v1/admin" + path))
        if method == "GET" and path == "/connections":
            return [{"connectionId": "conn-managed-1", "storageType": "managed", "isActive": True}]
        raise AssertionError(f"unexpected admin_data call: {method} {path}")

    def json(self, method: str, path: str, **_kwargs) -> dict:
        self.requests.append((method, path))
        if method == "POST" and path == "/api/v1/admin/import/upload":
            return self.import_reports.pop(0)
        raise AssertionError(f"unexpected json call: {method} {path}")

    def request(self, method: str, path: str, **_kwargs):
        self.requests.append((method, path))
        return SimpleNamespace(status_code=self.delete_statuses.get(path, 204))


def test_remove_all_deletes_imported_table_in_its_reported_schema():
    stack = _StubStack([
        {"success": True, "failedFeatureCount": 0, "schema": "public", "physicalTableName": "lr_pts"},
    ])
    resources = RoundResources(stack, "lr")
    resources.import_geojson("pts", {"type": "FeatureCollection", "features": []})

    leftovers = resources.remove_all()

    assert leftovers == []
    deletes = [path for method, path in stack.requests if method == "DELETE"]
    assert deletes == ["/api/v1/admin/connections/conn-managed-1/tables/public/lr_pts"]


def test_remove_all_defaults_missing_or_empty_schema_to_honua_data_and_reports_errors():
    fail_path = "/api/v1/admin/connections/conn-managed-1/tables/custom/lr_fail"
    stack = _StubStack(
        [
            {"success": True, "failedFeatureCount": 0, "physicalTableName": "lr_default"},
            {"success": True, "failedFeatureCount": 0, "schema": "", "physicalTableName": "lr_empty"},
            {"success": True, "failedFeatureCount": 0, "schema": "custom", "physicalTableName": "lr_fail"},
        ],
        delete_statuses={
            "/api/v1/admin/connections/conn-managed-1/tables/honua_data/lr_empty": 404,
            fail_path: 500,
        },
    )
    resources = RoundResources(stack, "lr")
    for suffix in ("default", "empty", "fail"):
        resources.import_geojson(suffix, {"type": "FeatureCollection", "features": []})

    leftovers = resources.remove_all()

    deletes = [path for method, path in stack.requests if method == "DELETE"]
    assert deletes == [
        "/api/v1/admin/connections/conn-managed-1/tables/honua_data/lr_default",
        "/api/v1/admin/connections/conn-managed-1/tables/honua_data/lr_empty",
        fail_path,
    ]
    assert leftovers == ["table custom.lr_fail: 500"]
