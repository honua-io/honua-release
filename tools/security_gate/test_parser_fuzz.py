"""Unit tests for bounded deterministic parser fuzzing and workflow wiring."""

from __future__ import annotations

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from security_gate.client import TargetConfig  # noqa: E402
from security_gate.parser_fuzz import (  # noqa: E402
    FUZZ_SURFACES,
    FuzzConfig,
    replay_reproducer,
    run_parser_fuzzing,
)
from security_gate.xml_routes import SOAP_PATH, SOAP_READER_REFUSAL  # noqa: E402
import security_parser_fuzz as fuzz_cli  # noqa: E402

WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "gate-security-regression.yml"


@dataclass
class _StubState:
    fail_path_substring: str = ""
    leak_secret: str = ""
    geoservices_response: tuple[int, bytes] | None = None
    requests: list[tuple[str, str]] = field(default_factory=list)


def _make_handler(state: _StubState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _respond(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            state.requests.append((self.command, self.path))
            if self.path == "/healthz/ready":
                self._send(200, b'{"status":"ready"}')
                return
            if self.path.endswith("/FeatureServer?f=json"):
                self._send(200, b'{"layers":[{"id":0}]}')
                return
            if state.geoservices_response is not None and "/FeatureServer/" in self.path and "/query?" in self.path:
                self._send(*state.geoservices_response)
                return
            if state.fail_path_substring and state.fail_path_substring in self.path:
                self._send(500, b"unhandled crash")
                return
            if state.leak_secret and "/api/v1/admin/import/upload" in self.path:
                self._send(400, f"failed with {state.leak_secret}".encode("utf-8"))
                return
            self._send(400, SOAP_READER_REFUSAL.encode() if self.path == SOAP_PATH else b'{"error":"invalid input"}')

        def _send(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._respond()

        def do_POST(self) -> None:
            self._respond()

    return Handler


def _serve(state: _StubState) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def test_parser_fuzzing_covers_all_six_surfaces_deterministically() -> None:
    state = _StubState()
    server, url = _serve(state)
    try:
        target = TargetConfig(base_url=url, sink_url="", admin_key="secret-key-999", secrets=("secret-key-999",))
        cfg = FuzzConfig(seed=20261202, budget_s=15.0, per_case_timeout_s=2.0, max_cases_per_surface=4)
        first = run_parser_fuzzing(target, cfg)
        first_requests = list(state.requests)
        state.requests.clear()
        second = run_parser_fuzzing(target, cfg)
        second_requests = list(state.requests)
    finally:
        server.shutdown()
        server.server_close()
    assert tuple(row.surface for row in first.surfaces) == FUZZ_SURFACES
    assert all(row.cases_executed == 4 and row.failed == 0 and row.readiness_ok for row in first.surfaces)
    assert not first.failures
    assert first_requests == second_requests
    assert second.seed == 20261202


def test_parser_fuzzing_emits_reproducer_on_5xx_and_replays(tmp_path: Path) -> None:
    state = _StubState(fail_path_substring="/wfs")
    server, url = _serve(state)
    try:
        out_path = tmp_path / "fuzz-report.json"
        repro_path = tmp_path / "reproducers.json"
        exit_code = fuzz_cli.main([
            "--base-url", url,
            "--admin-key", "super-secret-admin-key",
            "--seed", "42",
            "--budget-seconds", "10",
            "--max-cases-per-surface", "2",
            "--out", str(out_path),
            "--reproducers-out", str(repro_path),
        ])
        assert exit_code == 1
        report = json.loads(out_path.read_text(encoding="utf-8"))
        repro = json.loads(repro_path.read_text(encoding="utf-8"))
        assert report["status"] == "FAIL"
        assert repro["reproducers"]
        assert all(entry["surface"] == "xml-wfs-soap" for entry in repro["reproducers"])
        assert all(entry["status"] == 500 for entry in repro["reproducers"])
        target = TargetConfig(base_url=url, sink_url="", admin_key="super-secret-admin-key")
        replayed = replay_reproducer(target, repro["reproducers"][0], timeout_s=2.0)
        assert replayed is not None and replayed.status == 500
    finally:
        server.shutdown()
        server.server_close()


def test_parser_fuzzing_redacts_secrets_and_fails_on_error_leak(tmp_path: Path) -> None:
    secret = "TopSecretAdminKey123!"
    state = _StubState(leak_secret=secret)
    server, url = _serve(state)
    try:
        out_path = tmp_path / "fuzz-report.json"
        repro_path = tmp_path / "reproducers.json"
        exit_code = fuzz_cli.main([
            "--base-url", url,
            "--admin-key", secret,
            "--seed", "7",
            "--budget-seconds", "10",
            "--max-cases-per-surface", "2",
            "--out", str(out_path),
            "--reproducers-out", str(repro_path),
        ])
        assert exit_code == 1
        raw_repro = repro_path.read_text(encoding="utf-8")
        assert secret not in raw_repro
        repro = json.loads(raw_repro)
        assert any(entry["surface"] == "zip-import" and "error detail leak" in entry["reason"] for entry in repro["reproducers"])
    finally:
        server.shutdown()
        server.server_close()


def test_parser_fuzzing_fails_closed_when_budget_leaves_surfaces_untested(tmp_path: Path) -> None:
    state = _StubState()
    server, url = _serve(state)
    try:
        out_path = tmp_path / "budget-report.json"
        repro_path = tmp_path / "budget-reproducers.json"
        exit_code = fuzz_cli.main([
            "--base-url", url,
            "--seed", "99",
            "--budget-seconds", "0",
            "--max-cases-per-surface", "2",
            "--out", str(out_path),
            "--reproducers-out", str(repro_path),
        ])
        assert exit_code == 1
        report = json.loads(out_path.read_text(encoding="utf-8"))
        assert report["status"] == "FAIL"
        assert len(report["surfaces"]) == len(FUZZ_SURFACES)
        assert all(row["cases_executed"] == 0 and row["failed"] == 1 for row in report["surfaces"])
    finally:
        server.shutdown()
        server.server_close()


def test_security_regression_workflow_runs_parser_fuzzing_and_uploads_reproducers() -> None:
    doc = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = doc["jobs"]["security-regression"]["steps"]
    fuzz_steps = [step for step in steps if "security_parser_fuzz.py" in str(step.get("run", ""))]
    assert len(fuzz_steps) == 1
    upload_steps = [
        step for step in steps
        if "parser-fuzz-reproducers.json" in str((step.get("with") or {}).get("path", ""))
    ]
    assert len(upload_steps) == 1
    assert upload_steps[0].get("if") == "always()"


def _fuzz_with_geoservices_body(
    payload: dict[str, object], secrets: tuple[str, ...] = ()
):
    body = json.dumps(payload).encode("utf-8")
    state = _StubState(geoservices_response=(200, body))
    server, url = _serve(state)
    try:
        target = TargetConfig(base_url=url, sink_url="", admin_key=secrets[0] if secrets else "key-1", secrets=secrets)
        cfg = FuzzConfig(seed=11, budget_s=10.0, per_case_timeout_s=2.0, max_cases_per_surface=2)
        return run_parser_fuzzing(target, cfg)
    finally:
        server.shutdown()
        server.server_close()


def test_parser_fuzzing_fails_on_http_200_geoservices_500_and_invalid_codes(tmp_path: Path) -> None:
    payloads = (
        {"error": {"code": 500, "message": "Internal server error"}},
        {"error": {"code": True, "message": "Invalid code type"}},
        {"error": {"code": "500", "message": "String error code"}},
        {"error": {"message": "Missing error code"}},
    )
    for payload in payloads:
        result = _fuzz_with_geoservices_body(payload)
        where_failures = [item for item in result.failures if item.surface == "geoservices-where"]
        assert len(where_failures) == 2
        assert all(item.status == 200 for item in where_failures)

    state = _StubState(geoservices_response=(200, json.dumps(payloads[0]).encode("utf-8")))
    server, url = _serve(state)
    try:
        out_path = tmp_path / "geo-500-report.json"
        repro_path = tmp_path / "geo-500-reproducers.json"
        exit_code = fuzz_cli.main([
            "--base-url", url,
            "--seed", "11",
            "--budget-seconds", "10",
            "--max-cases-per-surface", "2",
            "--out", str(out_path),
            "--reproducers-out", str(repro_path),
        ])
        assert exit_code == 1
        report = json.loads(out_path.read_text(encoding="utf-8"))
        repro = json.loads(repro_path.read_text(encoding="utf-8"))
        assert report["status"] == "FAIL"
        assert repro["reproducers"]
        assert all(entry["surface"] == "geoservices-where" for entry in repro["reproducers"])
        replayed = replay_reproducer(TargetConfig(base_url=url, sink_url="", admin_key=""), repro["reproducers"][0], timeout_s=2.0)
        assert replayed is not None and replayed.status == 200 and "500" in replayed.reason
    finally:
        server.shutdown()
        server.server_close()


def test_parser_fuzzing_fails_on_http_200_geoservices_error_leaks() -> None:
    secret = "GeoSecretToken987!"
    expected_markers = ("npgsql-driver", "postgres-exception", "dotnet-stack-frame", "source-path-app-src", "echoed-secret")
    for code in (400, 500):
        leaky_payload = {
            "error": {
                "code": code,
                "message": f"Npgsql.PostgresException: failed\n   at Honua.Exec() in /app/src/Query.cs ({secret})",
            }
        }
        result = _fuzz_with_geoservices_body(leaky_payload, secrets=(secret,))
        where_failures = [item for item in result.failures if item.surface == "geoservices-where"]
        assert len(where_failures) == 2
        for failure in where_failures:
            assert failure.status == 200
            assert "error detail leak" in failure.reason
            assert all(marker in failure.reason for marker in expected_markers)
            assert secret not in failure.reason


def test_parser_fuzzing_accepts_clean_http_200_and_4xx_geoservices_responses() -> None:
    for payload in (
        {"features": []},
        {"error": {"code": 400, "message": "Invalid where expression"}},
    ):
        result = _fuzz_with_geoservices_body(payload)
        assert not result.failures
        assert all(row.failed == 0 and row.readiness_ok for row in result.surfaces)
