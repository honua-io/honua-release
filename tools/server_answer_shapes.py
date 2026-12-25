"""The bodies in which the server refuses a request, for the stand-in servers of the tests."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any

ADMIN_PROBLEM = "https://honua.io/problems/admin"
PROTOCOL_PROBLEM = "about:blank"


def problem(status: int, detail: str = "refused", kind: str = ADMIN_PROBLEM) -> dict[str, Any]:
    """Refused sign-ins and import requests under the admin routes, and refusals under the OGC API routes.

    WFS and OData refuse in formats of their own.
    """
    return {"type": kind, "title": HTTPStatus(status).phrase, "status": status, "detail": detail}


def failure(message: str = "refused") -> dict[str, Any]:
    """Refused changes of keys, connections, tables and layers."""
    return {"success": False, "message": message}
