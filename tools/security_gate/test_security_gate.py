"""Offline unit tests for the candidate-bound security regression gate."""

from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import re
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

from security_gate.checks_boundary import (  # noqa: E402
    run_auth_checks,
    run_outbound_url_checks,
    run_parser_bound_checks,
    run_resource_limit_checks,
)
from security_gate.client import (  # noqa: E402
    HttpResult,
    TargetConfig,
    check_readiness,
    find_error_leaks,
)
import security_regression_gate as gate_cli  # noqa: E402

WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "gate-security-regression.yml"
SINK_MODULE_PATH = REPO_ROOT / "e2e" / "harness" / "outbound_sink.py"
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
    reject_all_auth: bool = False
    missing_resources: bool = False
    disable_cross_site_guard: bool = False
    leak_npgsql_on_parser: bool = False
    fail_500_on_parser: bool = False
    fail_500_on_resource: bool = False
    allow_unauth_connections: bool = False
    readiness_status: int = 200
    readiness_delay_s: float = 0.0


class _MockCandidateServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, faults: _FaultConfig) -> None:
        self.faults = faults
        super().__init__(("127.0.0.1", 0), _MockCandidateHandler)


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

    def _reply_with_cookie(self, payload: dict[str, object], cookie: str) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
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
        if SESSION_TEST_COOKIE not in cookie or csrf != CSRF_TEST_TOKEN:
            return False
        return not self._is_cross_site_request()

    def _handle_health(self) -> None:
        faults = self.server.faults
        if faults.readiness_delay_s > 0:
            time.sleep(faults.readiness_delay_s)
        self._reply_json(faults.readiness_status, {"status": "ready"})

    def _handle_parser_or_resource_get(self, path: str, query: str) -> None:
        faults = self.server.faults
        if faults.missing_resources:
            self._reply_json(404, {"error": "not found"})
            return
        params = parse_qs(query)
        is_parser = (
            "filter" in params or "$filter" in params or "SLD_BODY" in params
            or ("where" in params and params["where"] != ["1=1"])
        )
        if is_parser:
            self._reply_parser_error()
            return
        if faults.fail_500_on_resource:
            self._reply_json(500, {"error": "internal error"})
            return
        if path.startswith("/ogc/tiles/"):
            self._reply_json(400, {"error": "tile zoom out of range"})
            return
        self._reply_json(200, {"features": [], "count": 2, "bounded": True})

    def _reply_parser_error(self) -> None:
        faults = self.server.faults
        if faults.fail_500_on_parser:
            self._reply_json(500, {"error": "unhandled server error"})
            return
        if faults.leak_npgsql_on_parser:
            self._write_response(400, b"Npgsql.PostgresException: syntax error\n   at Honua.Query in /app/src/Query.cs")
            return
        self._reply_json(400, {"error": "invalid syntax"})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/healthz/ready":
            self._handle_health()
            return
        if parsed.path == "/api/v1/admin/auth/csrf":
            self._reply_with_cookie({"requestToken": CSRF_TEST_TOKEN}, "honua_csrf=ok; Path=/")
            return
        if parsed.path == "/api/v1/admin/connections" and (self._has_valid_api_key() or self.server.faults.allow_unauth_connections):
            self._reply_json(200, {"connections": []})
            return
        if parsed.path.startswith(("/api/v1/admin/", "/api/v1/console/", "/api/v1/operations/")):
            self._reply_json(401, {"error": "unauthorized"})
            return
        self._handle_parser_or_resource_get(parsed.path, parsed.query)

    def _handle_upload_url(self) -> None:
        if not self._has_valid_api_key():
            self._reply_json(401, {"error": "unauthorized"})
            return
        if self.server.faults.trigger_outbound_hit and self.server.faults.sink_url:
            urllib.request.urlopen(f"{self.server.faults.sink_url}/probe", timeout=3).read()
        self._reply_json(400, {"error": "non-public sourceUrl blocked"})

    def _handle_session_login(self, raw: bytes) -> None:
        payload = json.loads(raw or b"{}")
        csrf = self.headers.get("X-Honua-CSRF", "")
        if payload.get("password") == ADMIN_TEST_KEY and csrf == CSRF_TEST_TOKEN and not self.server.faults.reject_all_auth:
            self._reply_with_cookie({"authenticated": True}, f"{SESSION_TEST_COOKIE}; Path=/")
            return
        self._reply_json(401, {"error": "invalid credentials"})

    def do_POST(self) -> None:  # noqa: N802
        raw = self._read_body()
        path = urlsplit(self.path).path
        if path == "/api/v1/admin/auth/session":
            self._handle_session_login(raw)
            return
        if path == "/api/v1/admin/import/upload-url":
            self._handle_upload_url()
            return
        if path == "/api/v1/admin/connections/test" and (self._has_valid_api_key() or self._has_valid_session()):
            self._reply_json(400, {"error": "non-public host blocked"})
            return
        if path in {"/wfs", "/ogc/features/collections/7/items"}:
            self._reply_json(404, {"error": "not found"}) if self.server.faults.missing_resources else self._reply_parser_error()
            return
        self._reply_json(401, {"error": "unauthorized"})


@pytest.fixture()
def harness():
    sink_mod = _load_sink_module()
    sink = sink_mod.create_sink_server("127.0.0.1", 0)
    sink_url = f"http://127.0.0.1:{sink.server_address[1]}"
    faults = _FaultConfig(sink_url=sink_url)
    candidate = _MockCandidateServer(faults)
    base_url = f"http://127.0.0.1:{candidate.server_address[1]}"
    for srv in (sink, candidate):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    target = TargetConfig(
        base_url=base_url,
        sink_url=sink_url,
        admin_key=ADMIN_TEST_KEY,
        secrets=(ADMIN_TEST_KEY,),
    )
    try:
        yield target, faults
    finally:
        candidate.shutdown()
        candidate.server_close()
        sink.shutdown()
        sink.server_close()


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
        "service": "maui-zoning",
        "layers": {"maui_zoning": 2},
        "demo": {"maui-inspections": {"layerId": 7}},
    }), encoding="utf-8")
    out_json = tmp_path / "security-regression-report.json"
    code = gate_cli.main([
        "--base-url", target.base_url, "--sink-url", target.sink_url,
        "--seed-manifest", str(seed_path), "--admin-key", ADMIN_TEST_KEY,
        "--server-sha", "a" * 40, "--server-digest", f"sha256:{'b' * 64}",
        "--lock-digest", f"sha256:{'c' * 64}", "--out", str(out_json),
    ])
    assert code == 0
    raw_json = out_json.read_text(encoding="utf-8")
    report = json.loads(raw_json)
    assert report["status"] == "PASS" and report["summary"]["failed"] == 0
    assert ADMIN_TEST_KEY not in raw_json
    md_text = out_json.with_suffix(".md").read_text(encoding="utf-8")
    assert "Security Regression Gate: PASS" in md_text and ADMIN_TEST_KEY not in md_text


def test_simulated_outbound_hit_and_broken_admin_auth_fail_group_1(harness):
    target, faults = harness
    faults.trigger_outbound_hit = True
    outcomes = run_outbound_url_checks(target)
    audit = next(item for item in outcomes if item.name == "sink-zero-hits")
    assert not audit.passed and "unexpected outbound hits" in audit.detail

    faults.trigger_outbound_hit = False
    faults.reject_all_auth = True
    auth_fail_outcomes = run_outbound_url_checks(target)
    control = next(item for item in auth_fail_outcomes if item.name == "admin-auth-control")
    upload = next(item for item in auth_fail_outcomes if item.name == "upload-url-loopback-ipv4")
    assert not control.passed and not upload.passed


def test_missing_seeded_resources_fail_groups_2_and_4(harness):
    target, faults = harness
    faults.missing_resources = True
    parser_outcomes = run_parser_bound_checks(target)
    resource_outcomes = run_resource_limit_checks(target)
    assert any(not item.passed and item.name == "control-ogc-items" for item in parser_outcomes)
    assert any(not item.passed and item.name == "cql2-deep-nesting" for item in parser_outcomes)
    assert any(not item.passed and item.name == "oversized-ogc-limit" for item in resource_outcomes)


def test_error_leak_detection_and_group_2_failure(harness):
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
    assert any(not item.passed and "npgsql-driver" in item.detail for item in run_parser_bound_checks(target))


def test_http_500_fails_groups_2_and_4(harness):
    target, faults = harness
    faults.fail_500_on_parser = True
    assert any(not item.passed and item.status == 500 for item in run_parser_bound_checks(target))
    faults.fail_500_on_parser = False
    faults.fail_500_on_resource = True
    assert any(not item.passed for item in run_resource_limit_checks(target))


def test_auth_and_cross_site_csrf_regressions_fail_group_3(harness):
    target, faults = harness
    faults.allow_unauth_connections = True
    conn_check = next(item for item in run_auth_checks(target) if item.name == "unauth-admin-connections")
    assert not conn_check.passed and conn_check.status == 200

    faults.allow_unauth_connections = False
    faults.disable_cross_site_guard = True
    csrf_outcomes = run_auth_checks(target)
    sec_fetch = next(item for item in csrf_outcomes if item.name == "cross-site-sec-fetch-site")
    origin_only = next(item for item in csrf_outcomes if item.name == "cross-site-origin-only")
    assert not sec_fetch.passed and not origin_only.passed


def test_readiness_check_detects_unhealthy_and_slow_server(harness):
    target, faults = harness
    faults.readiness_status = 503
    assert not check_readiness(target).passed
    faults.readiness_status = 200
    faults.readiness_delay_s = 0.08
    assert not check_readiness(target, max_ms=10.0).passed


def test_workflow_contract_enforces_pins_seeding_https_digests_restarts_and_artifact():
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    triggers = doc.get(True) or doc.get("on")
    assert {"server_sha", "server_digest", "platform_lock_digest"} <= set(triggers["workflow_dispatch"]["inputs"])
    assert any(item.get("cron") == "0 9 * * 0" for item in triggers["schedule"])

    steps = doc["jobs"]["security-regression"]["steps"]
    uses_values = [step["uses"] for step in steps if "uses" in step]
    assert uses_values and all(SHA_PIN_RE.fullmatch(value) for value in uses_values)
    for required in ("compose.security-regression.yml", "RepoDigests", "RestartCount", "seed/seed.sh", "--seed-manifest", "--https-base-url", "E2E_HTTPS"):
        assert required in raw
    stop_steps = [step for step in steps if "boot.sh down" in step.get("run", "")]
    assert stop_steps and stop_steps[0].get("if") == "always()"
    upload_steps = [step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert upload_steps and upload_steps[0]["with"]["name"] == "security-regression-report"
