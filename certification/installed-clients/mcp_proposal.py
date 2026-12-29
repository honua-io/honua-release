"""Shared MCP resource reading and human-approved proposal helpers for installed-client drivers."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "e2e" / "harness" / "lib") not in sys.path:
    sys.path.insert(0, str(ROOT / "e2e" / "harness" / "lib"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import human_approval  # noqa: E402
from mcp_result_frame import FrameError, unframe_resource_result  # noqa: E402

MAX_PAGES = 100
MAX_RESOURCE_BYTES = 8_000_000
FAILED_PROPOSAL_STATES = frozenset({"Failed", "Rejected", "RolledBack", "Cancelled"})


class McpResourceError(Exception):
    """Typed MCP JSON-RPC or resource-pagination failure."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


class ApprovalUnavailable(Exception):
    """Raised when the driver lacks the HTTPS endpoint or administrator password needed for approval."""


def unwrap_rpc_result(response: dict[str, Any]) -> dict[str, Any]:
    if "error" in response:
        error = response["error"] if isinstance(response["error"], dict) else {}
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        raise McpResourceError(str(data.get("code") or error.get("code")))
    result = response.get("result")
    if not isinstance(result, dict):
        raise McpResourceError("malformed-result")
    return result


def read_json_resource(request: Callable[[str, dict[str, Any]], dict[str, Any]], uri: str) -> dict[str, Any]:
    """Read and reassemble a paginated JSON MCP resource."""
    chunks: list[str] = []
    cursor: str | None = None
    seen: set[str] = set()
    size = 0
    for _ in range(MAX_PAGES):
        params = {"uri": uri, **({"cursor": cursor} if cursor else {})}
        result = unwrap_rpc_result(request("resources/read", params))
        chunk = _extract_chunk(result, uri)
        size += len(chunk)
        if size > MAX_RESOURCE_BYTES:
            raise McpResourceError("resource-too-large")
        chunks.append(chunk)
        cursor = _next_cursor(result.get("nextCursor"), seen)
        if cursor is None:
            return _parse_object("".join(chunks))
    raise McpResourceError("unbounded-pagination")


def _extract_chunk(result: dict[str, Any], uri: str) -> str:
    try:
        contents = unframe_resource_result(result).get("contents") or []
    except FrameError as exc:
        raise McpResourceError("malformed-resource") from exc
    if len(contents) != 1 or contents[0].get("uri") != uri or not isinstance(contents[0].get("text"), str):
        raise McpResourceError("malformed-resource")
    return contents[0]["text"]


def _next_cursor(cursor: Any, seen: set[str]) -> str | None:
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor or cursor in seen:
        raise McpResourceError("invalid-resource-cursor")
    seen.add(cursor)
    return cursor


def _parse_object(text: str) -> dict[str, Any]:
    document = json.loads(text)
    if not isinstance(document, dict):
        raise McpResourceError("malformed-resource-document")
    return document


def poll_approved_job(
    read_resource: Callable[[str], dict[str, Any]],
    proposal_id: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Read honua://proposals/{proposal_id} until the approved job id appears or the deadline passes."""
    deadline = time.monotonic() + timeout_seconds
    uri = f"honua://proposals/{proposal_id}"
    while True:
        record = read_resource(uri)
        job_id = record.get("executionOperationId")
        status = record.get("status")
        if (isinstance(job_id, str) and job_id) or status in FAILED_PROPOSAL_STATES or time.monotonic() >= deadline:
            return {"proposalId": proposal_id, "status": status, "jobId": job_id if isinstance(job_id, str) and job_id else None}
        time.sleep(0.5)


def approve_in_session(plan: dict[str, Any], proposal_id: str, password: str) -> dict[str, Any]:
    """Approve a proposal in a Console password session through the isolated child helper."""
    human = plan.get("humanApproval") or {}
    if not human.get("baseUrl") or not password:
        raise ApprovalUnavailable(
            "the human approval session needs the candidate's HTTPS endpoint and the administrator password"
        )
    result = human_approval.approve_in_child(human["baseUrl"], proposal_id, password, human.get("cafile"))
    return {key: result.get(key) for key in ("result", "status", "approvalChannel", "stage", "httpStatus")}
