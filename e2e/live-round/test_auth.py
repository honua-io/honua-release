"""Credentials: a refused key is refused on every surface, and a read-only key cannot write.

Refused-key cases spend the round's failed-login budget and run last (conftest.py)."""
from __future__ import annotations

import json
import subprocess

import pytest

from conftest import ANCHOR, PROJECTED_SRID
from probes import has_document
from test_writes import WfsFeature, wfs_insert

NOT_A_KEY = "hnua_liveRoundNotARealKeyAAAAAAAAAAAAAAAAAAA"
MCP_INITIALIZE = {"jsonrpc": "2.0", "id": 42, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "live-round", "version": "1"}}}


@pytest.mark.failed_login
@pytest.mark.parametrize("path", [
    "/ogc/features/collections",
    "/stac/search?limit=1",
    "/odata/Layers",
    "/wfs?service=WFS&request=GetCapabilities",
    "/api/v1/admin/version",
])
def test_an_unknown_key_gets_401(stack, failed_logins, path):
    failed_logins.spend()
    response = stack.get(path, key=NOT_A_KEY)
    assert response.status_code == 401 and has_document(response)


@pytest.mark.failed_login
def test_a_blank_key_gets_401(stack, failed_logins):
    failed_logins.spend()
    assert stack.get("/ogc/features", key="").status_code == 401


@pytest.mark.failed_login
def test_a_revoked_key_gets_401(stack, failed_logins, revoked_key):
    failed_logins.spend()
    status = stack.get("/stac/search?limit=1", key=revoked_key).status_code
    assert status == 401


@pytest.mark.failed_login
def test_gsr_refuses_an_unknown_key_in_its_error_envelope(stack, failed_logins):
    failed_logins.spend()
    error = stack.get("/rest/services", params={"f": "json"}, key=NOT_A_KEY).json().get("error") or {}
    assert error.get("code") == 499


@pytest.mark.failed_login
def test_mcp_refusal_echoes_the_request_id_on_a_streamed_body(stack, failed_logins):
    """curl uploads the body from stdin with no Content-Length: chunked on HTTP/1.1, a plain stream on HTTP/2.

    A hand-set Transfer-Encoding header would make curl chunk-frame the body inside HTTP/2 DATA frames,
    so the server would receive invalid JSON and rightly answer id null."""
    failed_logins.spend()
    completed = subprocess.run(
        ["curl", "-sS", "-A", stack.session.headers["User-Agent"], "-H", f"X-API-Key: {NOT_A_KEY}",
         "-H", "Content-Type: application/json",
         "-H", "Accept: application/json, text/event-stream", "-w", "\n%{http_code}",
         "-X", "POST", "-T", "-", stack.url("/mcp")],
        input=json.dumps(MCP_INITIALIZE).encode(), capture_output=True, check=True, timeout=60)
    body, status = completed.stdout.decode().rsplit("\n", 1)
    assert status == "401" and json.loads(body).get("id") == MCP_INITIALIZE["id"]


@pytest.mark.parametrize("protocol", ["odata", "wfs"])
def test_a_read_only_key_cannot_write(stack, projected_layer, reader_key, protocol):
    if protocol == "odata":
        response = stack.post(projected_layer.odata_features, key=reader_key, json={"name": "denied"})
    else:
        point = (f'<gml:Point srsName="urn:ogc:def:crs:EPSG::{PROJECTED_SRID}"><gml:pos>{ANCHOR["x"]} '
                 f'{ANCHOR["y"]}</gml:pos></gml:Point>')
        response = stack.post("/wfs", key=reader_key, headers={"Content-Type": "text/xml"},
                              data=wfs_insert(stack, projected_layer, WfsFeature("denied", point)))
    assert response.status_code == 403


def test_a_read_only_key_cannot_apply_grpc_edits(grpc, projected_layer, reader_key):
    result = grpc.call("ApplyEdits", {"serviceId": projected_layer.service, "layerId": projected_layer.index,
                                      "deletes": [1]}, key=reader_key)
    assert result.grpc_status == "7", result


def test_a_read_only_key_reads_its_service(stack, projected_layer, reader_key):
    response = stack.get(projected_layer.feature_server + "/query", key=reader_key,
                         params={"where": "1=1", "returnCountOnly": "true", "f": "json"})
    assert response.ok and response.json()["count"] > 0
