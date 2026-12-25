"""Administration routes that answer only with an admin key, and how they refuse a caller without one."""
from __future__ import annotations

from .client import RequestSpec, TargetConfig

SIGN_IN_REFUSAL = "API key required."
SIGN_IN_ROUTES = {
    "admin-autonomy-settings": "/api/v1/admin/observability/autonomy/settings",
    "operations-catalog": "/api/v1/operations",
}


def request_with_admin_key(target: TargetConfig, path: str) -> RequestSpec:
    return RequestSpec("GET", path, headers={"X-API-Key": target.admin_key})
