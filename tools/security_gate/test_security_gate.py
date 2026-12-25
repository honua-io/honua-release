"""Offline unit tests for the candidate-bound security regression gate."""

from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
import urllib.request

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from security_gate.checks_boundary import run_auth_checks, run_outbound_url_checks, run_parser_bound_checks, run_resource_limit_checks  # noqa: E402
from security_gate.client import HttpResult, TargetConfig, check_readiness, find_error_leaks, resolve_featureserver_layer  # noqa: E402
import security_regression_gate as gate_cli  # noqa: E402
from server_answer_shapes import PROTOCOL_PROBLEM, failure, problem  # noqa: E402

WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "gate-security-regression.yml"
COMPOSE_OVERLAY_PATH = REPO_ROOT / "e2e" / "harness" / "compose.security-regression.yml"
SINK_MODULE_PATH = REPO_ROOT / "e2e" / "harness" / "outbound_sink.py"
TLS_CERT_SCRIPT = REPO_ROOT / "e2e" / "harness" / "lib" / "tls-cert.sh"
ADMIN_TEST_KEY = "unit-test-ephemeral-admin-key-987654"
CSRF_TEST_TOKEN = "csrf-token-unit-test"
SESSION_TEST_COOKIE = "honua_admin_session=valid-session-unit-test"
SHA_PIN_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _load_sink_module():
    spec = importlib.util.spec_from_file_location("outbound_sink", SINK_MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class _FaultConfig:
    sink_url: str = ""
    trigger_outbound_hit: bool = False
    trigger_raw_tcp_hit: bool = False
    connection_test_200_fail: bool = False
    reject_all_auth: bool = False
    missing_resources: bool = False
    disable_cross_site_guard: bool = False
    cross_site_returns_400_csrf: bool = False
    same_origin_returns_400_csrf: bool = False
    mcp_response_mode: str = "http_401"
    leak_npgsql_on_parser: bool = False
    fail_500_on_parser: bool = False
    geoservices_error_code: int = 0
    fail_500_on_resource: bool = False
    allow_unauth_connections: bool = False
    seed_row_count: int = 162
    uncapped_features: int = 0
    readiness_status: int = 200
    readiness_delay_s: float = 0.0


class _MockCandidateServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, faults: _FaultConfig) -> None:
        self.faults = faults
        super().__init__(("127.0.0.1", 0), _MockCandidateHandler)


FEATURESERVER_LAYER_INDEX = 0


class _MockCandidateHandler(BaseHTTPRequestHandler):
    server: _MockCandidateServer

    def log_message(self, *args: object) -> None:
        return

    def _write_response(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reply_json(self, status: int, payload: dict[str, object]) -> None:
        self._write_response(status, json.dumps(payload).encode("utf-8"))

    def _refuse_admin(self, status: int, detail: str) -> None:
        self._reply_json(status, problem(status, detail))

    def _refuse_protocol(self, status: int, detail: str) -> None:
        self._reply_json(status, problem(status, detail, PROTOCOL_PROBLEM))

    def _reply_with_cookie(self, status: int, payload: dict[str, object] | None, cookie: str) -> None:
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        raw_len = self.headers.get("Content-Length", "0")
        return self.rfile.read(int(raw_len)) if raw_len.isdigit() and int(raw_len) > 0 else b""

    def _has_valid_api_key(self) -> bool:
        return not self.server.faults.reject_all_auth and self.headers.get("X-API-Key") == ADMIN_TEST_KEY

    def _is_cross_site_request(self) -> bool:
        if self.server.faults.disable_cross_site_guard:
            return False
        fetch_site = self.headers.get("Sec-Fetch-Site", "")
        if fetch_site:
            return fetch_site.lower() not in {"same-origin", "same-site", "none"}
        origin = self.headers.get("Origin", "")
        return bool(origin) and urlsplit(origin).hostname not in {"127.0.0.1", "localhost"}

    def _has_valid_session(self) -> bool:
        cookie = self.headers.get("Cookie", "")
        csrf = self.headers.get("X-Honua-CSRF", "")
        return SESSION_TEST_COOKIE in cookie and csrf == CSRF_TEST_TOKEN and not self._is_cross_site_request()

    def _handle_health(self) -> None:
        faults = self.server.faults
        if faults.readiness_delay_s > 0:
            time.sleep(faults.readiness_delay_s)
        self._reply_json(faults.readiness_status, {"status": "ready"})

    def _reply_feature_page(self) -> None:
        faults = self.server.faults
        size = faults.uncapped_features or min(faults.seed_row_count, 100)
        features = [{"id": idx} for idx in range(size)]
        self._reply_json(200, {"features": features, "count": faults.seed_row_count})

    def _handle_parser_or_resource_get(self, path: str, query: str) -> None:
        faults = self.server.faults
        if faults.missing_resources:
            self._refuse_protocol(404, "not found")
            return
        if "/FeatureServer/" in path and path.split("/FeatureServer/")[1].split("/")[0] != str(FEATURESERVER_LAYER_INDEX):
            self._reply_json(200, {"error": {"code": 400, "message": "Invalid layer"}})
            return
        params = parse_qs(query)
        is_parser = "filter" in params or "$filter" in params or "SLD_BODY" in params or ("where" in params and params["where"] != ["1=1"])
        if is_parser:
            self._reply_parser_error()
            return
        if faults.fail_500_on_resource:
            self._refuse_protocol(500, "internal error")
            return
        if path.startswith("/ogc/tiles/"):
            self._refuse_protocol(400, "tile zoom out of range")
            return
        self._reply_feature_page()

    def _reply_parser_error(self) -> None:
        faults = self.server.faults
        if faults.geoservices_error_code:
            self._reply_json(200, {"error": {"code": faults.geoservices_error_code, "message": "query error"}})
            return
        if faults.fail_500_on_parser:
            self._refuse_protocol(500, "unhandled server error")
            return
        if faults.leak_npgsql_on_parser:
            self._write_response(400, b"Npgsql.PostgresException: syntax error\n   at Honua.Query in /app/src/Query.cs")
            return
        self._refuse_protocol(400, "invalid syntax")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/healthz/ready":
            self._handle_health()
            return
        if parsed.path == "/api/v1/admin/auth/csrf":
            self._reply_with_cookie(200, {"requestToken": CSRF_TEST_TOKEN}, "honua_csrf=ok; Path=/")
            return
        if parsed.path == "/api/v1/admin/connections" and (self._has_valid_api_key() or self.server.faults.allow_unauth_connections):
            self._reply_json(200, {"success": True, "data": []})
            return
        if parsed.path.startswith(("/api/v1/admin/", "/api/v1/console/", "/api/v1/operations/")):
            self._refuse_admin(401, "unauthorized")
            return
        if parsed.path.endswith("/FeatureServer"):
            self._reply_json(200, {"layers": [{"id": FEATURESERVER_LAYER_INDEX}]})
            return
        self._handle_parser_or_resource_get(parsed.path, parsed.query)

    def _send_raw_tcp_to_sink(self) -> None:
        parsed = urlsplit(self.server.faults.sink_url)
        with socket.create_connection((parsed.hostname, parsed.port), timeout=2) as sock:
            sock.sendall(b"\x00\x00\x00\x08\x04\xd2\x16\x2f")

    def _handle_upload_url(self) -> None:
        if not self._has_valid_api_key():
            self._refuse_admin(401, "unauthorized")
            return
        if self.server.faults.trigger_outbound_hit and self.server.faults.sink_url:
            urllib.request.urlopen(f"{self.server.faults.sink_url}/probe", timeout=3).read()
        self._refuse_admin(400, "non-public sourceUrl blocked")

    def _handle_connection_test(self) -> None:
        faults = self.server.faults
        if self._is_cross_site_request() and faults.cross_site_returns_400_csrf:
            self._refuse_admin(400, "Browser session requests require same-origin HTTPS, the session's antiforgery cookie and a fresh X-Honua-CSRF token.")
            return
        if not self._is_cross_site_request() and faults.same_origin_returns_400_csrf:
            self._refuse_admin(400, "Browser session requests require same-origin HTTPS, the session's antiforgery cookie and a fresh X-Honua-CSRF token.")
            return
        if not (self._has_valid_api_key() or self._has_valid_session()):
            self._refuse_admin(401, "unauthorized")
            return
        if faults.trigger_raw_tcp_hit and faults.sink_url:
            self._send_raw_tcp_to_sink()
        if faults.connection_test_200_fail:
            self._reply_json(200, {"success": False, "data": {"isSuccessful": False}})
            return
        self._reply_json(400, failure("non-public host blocked"))

    def _handle_mcp_post(self) -> None:
        mode = self.server.faults.mcp_response_mode
        if mode == "jsonrpc_auth_denied":
            self._reply_json(200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "auth required", "data": {"code": "permission_denied", "requiresReauthentication": True}}})
            return
        if mode == "mcp_tool_error_auth_denied":
            self._reply_json(200, {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "structuredContent": {"status": "error", "code": "unauthenticated", "requiresReauthentication": True}, "content": [{"type": "text", "text": "auth required"}]}})
            return
        if mode == "mcp_tool_error_non_auth":
            self._reply_json(200, {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "structuredContent": {"status": "error", "code": "invalid_argument"}}})
            return
        if mode == "jsonrpc_result":
            self._reply_json(200, {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "ok"}]}})
            return
        if mode == "jsonrpc_non_auth_error":
            self._reply_json(200, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "invalid params", "data": {"code": "invalid_argument"}}})
            return
        self._reply_json(401, {"jsonrpc": "2.0", "id": None, "error": {
            "code": -32000, "message": "Authentication is required to use the MCP operator surface.",
            "data": {"code": "unauthenticated", "requiresReauthentication": True}}})

    def _handle_session_login(self, raw: bytes) -> None:
        payload = json.loads(raw or b"{}")
        csrf = self.headers.get("X-Honua-CSRF", "")
        if payload.get("password") == ADMIN_TEST_KEY and csrf == CSRF_TEST_TOKEN and not self.server.faults.reject_all_auth:
            self._reply_with_cookie(204, None, f"{SESSION_TEST_COOKIE}; Path=/")
            return
        self._write_response(401, b"")

    def do_POST(self) -> None:  # noqa: N802
        raw = self._read_body()
        path = urlsplit(self.path).path
        if path == "/api/v1/admin/auth/session":
            self._handle_session_login(raw)
            return
        if path == "/api/v1/admin/import/upload-url":
            self._handle_upload_url()
            return
        if path == "/api/v1/admin/connections/test":
            self._handle_connection_test()
            return
        if path == "/mcp":
            self._handle_mcp_post()
            return
        if path in {"/wfs", "/ogc/features/collections/7/items"}:
            self._refuse_protocol(404, "not found") if self.server.faults.missing_resources else self._reply_parser_error()
            return
        self._refuse_admin(401, "unauthorized")


def _wrap_tls(server: _MockCandidateServer, tls_dir: Path) -> None:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(tls_dir / "tls.crt"), str(tls_dir / "tls.key"))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)


@pytest.fixture()
def harness(tmp_path):
    tls_dir = tmp_path / "tls"
    subprocess.run(["bash", str(TLS_CERT_SCRIPT), str(tls_dir)], check=True, capture_output=True)
    sink = _load_sink_module().create_sink_server("127.0.0.1", 0)
    sink_url = f"http://127.0.0.1:{sink.server_address[1]}"
    faults = _FaultConfig(sink_url=sink_url)
    http_srv, https_srv = _MockCandidateServer(faults), _MockCandidateServer(faults)
    _wrap_tls(https_srv, tls_dir)
    for srv in (sink, http_srv, https_srv):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    target = TargetConfig(
        base_url=f"http://127.0.0.1:{http_srv.server_address[1]}", https_base_url=f"https://localhost:{https_srv.server_address[1]}",
        cafile=str(tls_dir / "tls.crt"), sink_url=sink_url, admin_key=ADMIN_TEST_KEY, secrets=(ADMIN_TEST_KEY,),
    )
    try:
        yield target, faults
    finally:
        for srv in (http_srv, https_srv, sink):
            srv.shutdown()
            srv.server_close()


def test_clean_hardened_server_passes_all_groups(harness):
    target, _ = harness
    for runner in (run_outbound_url_checks, run_parser_bound_checks, run_auth_checks, run_resource_limit_checks):
        outcomes = runner(target)
        assert outcomes and all(item.passed for item in outcomes), outcomes
    assert check_readiness(target).passed


def test_cli_runner_emits_report_with_seed_manifest_and_hides_secret(harness, tmp_path):
    target, _ = harness
    seed_path = tmp_path / "seed-manifest.json"
    seed_path.write_text(json.dumps({
        "service": "maui-zoning", "layers": {"maui_zoning": 2},
        "demo": {"maui-inspections": {"layerId": 7}},
    }), encoding="utf-8")
    out_json = tmp_path / "security-regression-report.json"
    code = gate_cli.main([
        "--base-url", target.base_url, "--https-base-url", target.https_base_url,
        "--cafile", str(target.cafile), "--sink-url", target.sink_url,
        "--seed-manifest", str(seed_path), "--max-page-size", "100",
        "--admin-key", ADMIN_TEST_KEY, "--server-sha", "a" * 40,
        "--server-digest", f"sha256:{'b' * 64}", "--lock-digest", f"sha256:{'c' * 64}",
        "--out", str(out_json),
    ])
    assert code == 0
    raw_json = out_json.read_text(encoding="utf-8")
    report = json.loads(raw_json)
    assert report["status"] == "PASS" and report["summary"]["failed"] == 0 and ADMIN_TEST_KEY not in raw_json
    md_text = out_json.with_suffix(".md").read_text(encoding="utf-8")
    assert "Security Regression Gate: PASS" in md_text and ADMIN_TEST_KEY not in md_text


def test_featureserver_probes_use_the_service_layer_index_not_the_storage_id(harness):
    target, _ = harness
    storage_id_target = TargetConfig(**{**target.__dict__, "layer_id": "2", "featureserver_layer": "2"})
    outcomes = {item.name: item for item in run_parser_bound_checks(storage_id_target)}
    assert not outcomes["control-featureserver-query"].passed
    resolved = resolve_featureserver_layer(storage_id_target)
    assert resolved.featureserver_layer == str(FEATURESERVER_LAYER_INDEX) and resolved.layer_id == "2"
    assert all(item.passed for item in run_parser_bound_checks(resolved))


def test_outbound_http_tcp_and_policy_regressions_fail_group_1(harness):
    target, faults = harness
    faults.trigger_outbound_hit = True
    assert not next(i for i in run_outbound_url_checks(target) if i.name == "sink-zero-hits").passed

    faults.trigger_outbound_hit, faults.trigger_raw_tcp_hit = False, True
    tcp_audit = next(i for i in run_outbound_url_checks(target) if i.name == "sink-zero-hits")
    assert not tcp_audit.passed and "TCP" in tcp_audit.detail

    faults.trigger_raw_tcp_hit, faults.connection_test_200_fail = False, True
    assert not next(i for i in run_outbound_url_checks(target) if i.name == "connection-test-internal-sink").passed

    faults.connection_test_200_fail, faults.reject_all_auth = False, True
    auth_fail = run_outbound_url_checks(target)
    assert not next(i for i in auth_fail if i.name == "admin-auth-control").passed
    assert not next(i for i in auth_fail if i.name == "upload-url-loopback-ipv4").passed


def test_missing_seeded_resources_and_uncapped_pages_fail_groups_2_and_4(harness):
    target, faults = harness
    faults.missing_resources = True
    assert any(not i.passed and i.name == "control-ogc-items" for i in run_parser_bound_checks(target))
    assert any(not i.passed and i.name == "oversized-ogc-limit" for i in run_resource_limit_checks(target))

    faults.missing_resources, faults.uncapped_features = False, 105
    uncapped = run_resource_limit_checks(target)
    assert not next(i for i in uncapped if i.name == "oversized-ogc-limit").passed
    assert not next(i for i in uncapped if i.name == "oversized-featureserver-page").passed

    faults.uncapped_features, faults.seed_row_count = 0, 12
    assert not next(i for i in run_resource_limit_checks(target) if i.name == "pagination-seed-exceeds-cap").passed


def test_error_leak_detection_and_http_500_fail_groups_2_and_4(harness):
    target, faults = harness
    secret = "super-secret-token-xyz"
    leaky = HttpResult(
        status=500, headers={},
        body=f"Npgsql.PostgresException: System.InvalidOperationException\n   at Honua.Query() in /app/src/Q.cs\n{secret}".encode(),
        elapsed_ms=12.0,
    )
    leaks = find_error_leaks(leaky, secrets=(secret,))
    assert {"npgsql-driver", "postgres-exception", "dotnet-stack-frame", "source-path-app-src", "dotnet-system-exception", "echoed-secret"} <= set(leaks)
    assert all(secret not in item for item in leaks)

    faults.leak_npgsql_on_parser = True
    assert any(not i.passed and "npgsql-driver" in i.detail for i in run_parser_bound_checks(target))
    faults.leak_npgsql_on_parser, faults.geoservices_error_code = False, 500
    assert not next(i for i in run_parser_bound_checks(target) if i.name == "featureserver-deep-where").passed
    faults.geoservices_error_code = 400
    assert next(i for i in run_parser_bound_checks(target) if i.name == "featureserver-deep-where").passed
    faults.geoservices_error_code, faults.fail_500_on_parser = 0, True
    assert any(not i.passed and i.status == 500 for i in run_parser_bound_checks(target))
    faults.fail_500_on_parser, faults.fail_500_on_resource = False, True
    assert any(not i.passed for i in run_resource_limit_checks(target))


def test_auth_and_real_https_cross_site_csrf_regressions_fail_group_3(harness):
    target, faults = harness
    faults.allow_unauth_connections = True
    conn_check = next(i for i in run_auth_checks(target) if i.name == "unauth-admin-connections")
    assert not conn_check.passed and conn_check.status == 200

    faults.allow_unauth_connections, faults.disable_cross_site_guard = False, True
    csrf_outcomes = run_auth_checks(target)
    assert next(i for i in csrf_outcomes if i.name == "same-origin-session-control").passed
    assert not next(i for i in csrf_outcomes if i.name == "cross-site-sec-fetch-site").passed
    assert not next(i for i in csrf_outcomes if i.name == "cross-site-origin-only").passed

    faults.disable_cross_site_guard, faults.cross_site_returns_400_csrf = False, True
    csrf_400 = run_auth_checks(target)
    assert next(i for i in csrf_400 if i.name == "same-origin-session-control").passed
    assert next(i for i in csrf_400 if i.name == "cross-site-sec-fetch-site").passed
    assert next(i for i in csrf_400 if i.name == "cross-site-origin-only").passed

    faults.same_origin_returns_400_csrf = True
    assert not next(i for i in run_auth_checks(target) if i.name == "same-origin-session-control").passed
    faults.cross_site_returns_400_csrf, faults.same_origin_returns_400_csrf = False, False

    faults.mcp_response_mode = "jsonrpc_auth_denied"
    assert next(i for i in run_auth_checks(target) if i.name == "unauth-mcp").passed
    faults.mcp_response_mode = "mcp_tool_error_auth_denied"
    assert next(i for i in run_auth_checks(target) if i.name == "unauth-mcp").passed
    faults.mcp_response_mode = "mcp_tool_error_non_auth"
    assert not next(i for i in run_auth_checks(target) if i.name == "unauth-mcp").passed
    faults.mcp_response_mode = "jsonrpc_result"
    assert not next(i for i in run_auth_checks(target) if i.name == "unauth-mcp").passed
    faults.mcp_response_mode = "jsonrpc_non_auth_error"
    assert not next(i for i in run_auth_checks(target) if i.name == "unauth-mcp").passed


def test_readiness_check_detects_unhealthy_and_slow_server(harness):
    target, faults = harness
    faults.readiness_status = 503
    assert not check_readiness(target).passed
    faults.readiness_status, faults.readiness_delay_s = 200, 0.08
    assert not check_readiness(target, max_ms=10.0).passed


@pytest.fixture
def security_workflow_steps():
    doc = yaml.load(WORKFLOW_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    return doc["on"], doc["jobs"]["security-regression"]["steps"]


def test_workflow_contract_enforces_pins_seeding_https_digests_restarts_and_artifact(security_workflow_steps):
    triggers, steps = security_workflow_steps
    assert {"server_sha", "server_digest", "platform_lock_digest"} <= set(triggers["workflow_dispatch"]["inputs"])
    assert set(triggers) == {"workflow_dispatch"}, "the promise dispatcher starts the daily candidate run"
    uses_values = [step["uses"] for step in steps if "uses" in step and not step["uses"].startswith("./")]
    assert uses_values and all(SHA_PIN_RE.fullmatch(value) for value in uses_values)
    serialized = WORKFLOW_PATH.read_text(encoding="utf-8")
    for required in ("compose.security-regression.yml", "RepoDigests", "RestartCount", "seed/seed.sh",
                     "--seed-manifest", "--max-page-size", "--https-base-url"):
        assert required in serialized
    boot_step = next(step for step in steps if step.get("name") == "Boot the exact candidate")
    assert boot_step["env"]["E2E_HTTPS"] == "on"
    stop_steps = [step for step in steps if "boot.sh down" in step.get("run", "")]
    assert stop_steps and stop_steps[0].get("if") == "always()"
    upload_steps = [step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert upload_steps and upload_steps[0]["with"]["name"] == "security-regression-report"


def test_production_security_workflow_requires_managed_custody(security_workflow_steps):
    _, steps = security_workflow_steps
    boot_steps = [step for step in steps if "boot.sh up" in step.get("run", "")]
    assert boot_steps
    assert all(step["env"]["E2E_REQUIRE_MANAGED_CUSTODY"] == "true" for step in boot_steps)
    seed = next(step["run"] for step in steps if step.get("name") == "Seed candidate fixtures")
    assert "honua.data_protection_keys" in seed
    assert "urn:honua:dataprotection:managed:v1" in seed
    assert 'test "$managed" = t' in seed

    # BaseLoader reads the Compose !reset sequence while preserving strings.
    services = yaml.load(COMPOSE_OVERLAY_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["services"]
    server = services["server"]
    env = server["environment"]
    assert server["env_file"] == []
    assert server["depends_on"]["kms"]["condition"] == "service_healthy"
    assert env["ASPNETCORE_ENVIRONMENT"] == "Production"
    assert env["Operations__SecretChannel__KeyRingProvider"] == "AwsKms"
    assert env["AWS_ENDPOINT_URL_KMS"] == "http://kms:4566"
    key_fields = ("AwsKmsKeyArn", "AwsKmsConnectionKeyArn")
    arns = {env[f"Operations__SecretChannel__{field}"] for field in key_fields}
    assert len(arns) == len(key_fields)
    for arn in arns:
        assert re.fullmatch(r"arn:aws:kms:us-east-1:000000000000:key/[0-9a-f-]{36}", arn)
        assert f"describe-key --key-id {arn.split('/')[-1]}" in services["kms"]["healthcheck"]["test"][1]
    assert "./kms-init.sh:/etc/localstack/init/ready.d/kms-init.sh:ro" in services["kms"]["volumes"]
    assert "Operations__SecretChannel__KeyRingSecret" not in env


def test_security_overlay_restricts_server_host_and_database_connections():
    env = yaml.load(COMPOSE_OVERLAY_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["services"]["server"]["environment"]
    assert env["AllowedHosts"] == "localhost;127.0.0.1;server" and env["HostValidation__AllowedHosts"] == ""
    assert [env[f"HostValidation__AllowedHosts__{i}"] for i in range(3)] == ["localhost", "127.0.0.1", "server"]
    assert env["Security__ConnectionAllowlist__AllowedHosts__0"] == "db"


def test_security_workflow_masks_ephemeral_run_credentials(security_workflow_steps, tmp_path):
    _, steps = security_workflow_steps
    cred_step = next(step for step in steps if step.get("name") == "Generate ephemeral run credentials")
    env_file = tmp_path / "github.env"
    proc = subprocess.run(["bash", "-euo", "pipefail", "-c", cred_step["run"]], env={**os.environ, "GITHUB_ENV": str(env_file)}, check=True, capture_output=True, text=True)
    generated = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines())
    assert set(generated) == {"E2E_API_KEY", "E2E_DB_PASSWORD"}
    api_key = generated["E2E_API_KEY"]
    assert len(api_key) >= 16 and any(c.isupper() for c in api_key) and any(c.islower() for c in api_key) and any(c.isdigit() for c in api_key) and any(not c.isalnum() for c in api_key)
    assert re.fullmatch(r"[0-9a-f]{48}", generated["E2E_DB_PASSWORD"])
    assert all(f"::add-mask::{val}" in proc.stdout for val in generated.values())
