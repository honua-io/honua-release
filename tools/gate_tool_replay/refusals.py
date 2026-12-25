"""Requests a scenario expects the server to refuse."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from live_failure_suite.service_api import ServiceError

METHOD_NOT_ALLOWED = 405


def refusal(request: Callable[[], Any]) -> int:
    """The status a request was refused with; 0 when it was not."""
    try:
        request()
    except ServiceError as error:
        return error.status
    return 0


def drop(request: Callable[[], Any]) -> None:
    """Drop a table; a server without that route leaves it, which is no fault of the tool."""
    status = refusal(request)
    if status not in (0, METHOD_NOT_ALLOWED):
        raise ServiceError(f"a table was not dropped: {status}", status)
