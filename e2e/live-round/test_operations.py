"""Temporal history, attachments, exports and MCP on the round's managed layer."""
from __future__ import annotations

import csv
import io
import json
import secrets

import pytest

from conftest import POINT_COUNT
from probes import gsr_count
from test_writes import gsr_apply_edits, gsr_point

TEMPORAL_ADDS = 3
MCP_ACCEPT = "application/json, text/event-stream"


def current_generation(stack, layer) -> int:
    return stack.get(layer.temporal + "/capabilities").json()["currentGeneration"]


@pytest.fixture(scope="module")
def temporal_window(stack, projected_layer):
    before = current_generation(stack, projected_layer)
    names = [f"hist_{secrets.token_hex(3)}" for _ in range(TEMPORAL_ADDS)]
    for name in names:
        gsr_apply_edits(stack, projected_layer, [gsr_point(name)])
    return before, current_generation(stack, projected_layer)


@pytest.mark.found_live("honua-server#11084")
@pytest.mark.parametrize("limit", [2, TEMPORAL_ADDS])
def test_temporal_diff_summary_counts_what_it_returns(stack, projected_layer, temporal_window, limit):
    before, after = temporal_window
    diff = stack.get(projected_layer.temporal + "/diff", params={"from": before, "to": after, "limit": limit}).json()
    summary = diff["summary"]
    classes = ("added", "removed", "attributeChanged", "geometryChanged")
    assert len(diff["changes"]) == limit == sum(summary[name] for name in classes)
    assert summary["total"] == TEMPORAL_ADDS


@pytest.mark.found_live("honua-server#10964")
def test_temporal_as_of_returns_attributes(stack, projected_layer, temporal_window):
    response = stack.get(projected_layer.temporal + "/as-of", params={"generation": temporal_window[0], "limit": 2})
    assert response.ok, response.text[:300]
    features = response.json()["features"]
    assert features and all(feature.get("attributes") or feature.get("properties") for feature in features)


def test_a_gsr_attachment_downloads_byte_identical(stack, projected_layer):
    object_id = gsr_apply_edits(stack, projected_layer, [gsr_point("attach")]).json()["addResults"][0]["objectId"]
    content = secrets.token_hex(1024).encode()
    base = f"{projected_layer.feature_server}/{object_id}"
    added = stack.post(base + "/addAttachment", data={"f": "json"},
                       files={"attachment": ("live.txt", content, "text/plain")}).json()
    attachment_id = added["addAttachmentResult"]["objectId"]
    assert stack.get(f"{base}/attachments/{attachment_id}").content == content
    deleted = stack.post(base + "/deleteAttachments", data={"f": "json", "attachmentIds": attachment_id}).json()
    assert deleted["deleteAttachmentResults"][0]["success"]


def test_an_admin_csv_export_carries_every_row(stack, source_layer):
    response = stack.get(f"/api/v1/admin/services/{source_layer.service}/layers/{source_layer.index}/export",
                         params={"format": "csv"})
    assert response.ok, response.text[:300]
    assert len(list(csv.DictReader(io.StringIO(response.text)))) == POINT_COUNT


def mcp_call(stack, tool: str, arguments: dict) -> dict:
    headers = {"Accept": MCP_ACCEPT}
    init = stack.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "live-round", "version": "1"}}})
    session = init.headers.get("Mcp-Session-Id")
    if session:
        headers["Mcp-Session-Id"] = session
    response = stack.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                         "params": {"name": tool, "arguments": arguments}})
    text = response.text
    payload = text[text.index("{"):] if text.startswith(("event:", "data:")) else text
    return json.loads(payload.split("\n")[0])["result"]


def test_mcp_counts_match_the_feature_service(stack, source_layer):
    result = mcp_call(stack, "honua_query_features", {
        "serviceId": f"svc-publish-{source_layer.service}", "serviceLayerIndex": source_layer.index,
        "returnCountOnly": True})
    assert result.get("isError") is False
    assert result["structuredContent"]["count"] == gsr_count(stack, source_layer) == POINT_COUNT
