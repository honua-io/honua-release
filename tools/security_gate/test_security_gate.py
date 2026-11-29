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

    def _reply_text(self, status: int, body: bytes) -> None:
        self._write_response(status, body)

    def _read_body(self) -> bytes:
        raw_len = self.headers.get("Content-Length", "0")
        return self.rfile.read(int(raw_len)) if raw_len.isdigit() and int(raw_len) > 0 else b""

    def _handle_health(self) -> None:
        faults = self.server.faults
        if faults.readiness_delay_s > 0:
            time.sleep(faults.readiness_delay_s)
        self._reply_json(faults.readiness_status, {"status": "ready"})

    def _handle_parser_or_resource_get(self, path: str, query: str) -> None:
        faults = self.server.faults
        params = parse_qs(query)
        is_parser = (
            "filter" in params
            or "$filter" in params
            or "SLD_BODY" in params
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
        self._reply_json(200, {"features": [], "bounded": True})

    def _reply_parser_error(self) -> None:
        faults = self.server.faults
        if faults.fail_500_on_parser:
            self._reply_json(500, {"error": "unhandled server error"})
            return
        if faults.leak_npgsql_on_parser:
            self._reply_text(
                400,
                b"Npgsql.PostgresException: syntax error\n   at Honua.Server.Query in /app/src/Query.cs:line 42",
            )
            return
        self._reply_json(400, {"error": "invalid syntax"})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/healthz/ready":
            self._handle_health()
            return
        if parsed.path.startswith(("/api/v1/admin/", "/api/v1/console/", "/api/v1/operations/")):
            if parsed.path == "/api/v1/admin/connections" and self.server.faults.allow_unauth_connections:
                self._reply_json(200, {"connections": []})
                return
            self._reply_json(401, {"error": "unauthorized"})
            return
        self._handle_parser_or_resource_get(parsed.path, parsed.query)

    def _handle_upload_url(self) -> None:
        if self.headers.get("X-API-Key") != ADMIN_TEST_KEY:
            self._reply_json(401, {"error": "unauthorized"})
            return
        if self.server.faults.trigger_outbound_hit and self.server.faults.sink_url:
            urllib.request.urlopen(f"{self.server.faults.sink_url}/probe", timeout=3).read()
        self._reply_json(400, {"error": "non-public sourceUrl blocked"})

    def do_POST(self) -> None:  # noqa: N802
        self._read_body()
        path = urlsplit(self.path).path
        if path == "/api/v1/admin/import/upload-url":
            self._handle_upload_url()
            return
        if path == "/api/v1/admin/connections/test" and self.headers.get("X-API-Key") == ADMIN_TEST_KEY:
            self._reply_json(400, {"error": "non-public host blocked"})
            return
        if path in {"/wfs", "/ogc/features/collections/default/items"}:
            self._reply_parser_error()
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

    threads = [
        threading.Thread(target=sink.serve_forever, daemon=True),
        threading.Thread(target=candidate.serve_forever, daemon=True),
    ]
    for thread in threads:
        thread.start()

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
    for runner in (
        run_outbound_url_checks,
        run_parser_bound_checks,
        run_auth_checks,
        run_resource_limit_checks,
    ):
        outcomes = runner(target)
        assert outcomes and all(item.passed for item in outcomes), outcomes
    assert check_readiness(target).passed


def test_cli_runner_emits_report_and_hides_secret(harness, tmp_path):
    target, _ = harness
    out_json = tmp_path / "security-regression-report.json"
    code = gate_cli.main(
        [
            "--base-url", target.base_url,
            "--sink-url", target.sink_url,
            "--admin-key", ADMIN_TEST_KEY,
            "--server-sha", "a" * 40,
            "--server-digest", f"sha256:{'b' * 64}",
            "--lock-digest", f"sha256:{'c' * 64}",
            "--out", str(out_json),
        ]
    )
    assert code == 0
    raw_json = out_json.read_text(encoding="utf-8")
    report = json.loads(raw_json)
    assert report["status"] == "PASS"
    assert report["summary"]["failed"] == 0
    assert ADMIN_TEST_KEY not in raw_json
    md_text = out_json.with_suffix(".md").read_text(encoding="utf-8")
    assert "Security Regression Gate: PASS" in md_text
    assert ADMIN_TEST_KEY not in md_text


def test_simulated_outbound_hit_fails_group_1(harness):
    target, faults = harness
    faults.trigger_outbound_hit = True
    outcomes = run_outbound_url_checks(target)
    audit = next(item for item in outcomes if item.name == "sink-zero-hits")
    assert not audit.passed
    assert "unexpected outbound hits" in audit.detail


def test_error_leak_detection_and_group_2_failure(harness):
    target, faults = harness
    secret = "super-secret-token-xyz"
    leaky = HttpResult(
        status=500,
        headers={},
        body=(
            f"Npgsql.PostgresException: System.InvalidOperationException\n"
            f"   at Honua.Query() in /app/src/Query.cs\n{secret}"
        ).encode("utf-8"),
        elapsed_ms=12.0,
    )
    leaks = find_error_leaks(leaky, secrets=(secret,))
    assert "npgsql-driver" in leaks
    assert "postgres-exception" in leaks
    assert "dotnet-stack-frame" in leaks
    assert "source-path-app-src" in leaks
    assert "dotnet-system-exception" in leaks
    assert "echoed-secret" in leaks
    assert all(secret not in item for item in leaks)

    faults.leak_npgsql_on_parser = True
    outcomes = run_parser_bound_checks(target)
    assert any(not item.passed and "npgsql-driver" in item.detail for item in outcomes)


def test_http_500_fails_groups_2_and_4(harness):
    target, faults = harness
    faults.fail_500_on_parser = True
    parser_outcomes = run_parser_bound_checks(target)
    assert any(not item.passed and item.status == 500 for item in parser_outcomes)

    faults.fail_500_on_parser = False
    faults.fail_500_on_resource = True
    resource_outcomes = run_resource_limit_checks(target)
    assert any(not item.passed for item in resource_outcomes)


def test_unauthenticated_200_on_admin_connections_fails_group_3(harness):
    target, faults = harness
    faults.allow_unauth_connections = True
    outcomes = run_auth_checks(target)
    conn_check = next(item for item in outcomes if item.name == "unauth-admin-connections")
    assert not conn_check.passed
    assert conn_check.status == 200


def test_readiness_check_detects_unhealthy_and_slow_server(harness):
    target, faults = harness
    faults.readiness_status = 503
    assert not check_readiness(target).passed

    faults.readiness_status = 200
    faults.readiness_delay_s = 0.08
    assert not check_readiness(target, max_ms=10.0).passed


def test_workflow_contract_enforces_pins_digests_restarts_and_artifact():
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    triggers = doc.get(True) or doc.get("on")
    dispatch_inputs = triggers["workflow_dispatch"]["inputs"]
    assert {"server_sha", "server_digest", "platform_lock_digest"} <= set(dispatch_inputs)
    assert any(item.get("cron") == "0 9 * * 0" for item in triggers["schedule"])

    job = doc["jobs"]["security-regression"]
    steps = job["steps"]
    uses_values = [step["uses"] for step in steps if "uses" in step]
    assert uses_values
    assert all(SHA_PIN_RE.fullmatch(value) for value in uses_values)

    assert "e2e/harness/compose.security-regression.yml" in raw
    assert "RepoDigests" in raw
    assert "RestartCount" in raw
    assert "tools/security_regression_gate.py" in raw
    stop_steps = [step for step in steps if "boot.sh down" in step.get("run", "")]
    assert stop_steps and stop_steps[0].get("if") == "always()"
    upload_steps = [step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert upload_steps and upload_steps[0]["with"]["name"] == "security-regression-report"
