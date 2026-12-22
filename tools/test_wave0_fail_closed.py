"""Fail-closed contract tests for gate enforcement, dispatch, and round receipts."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

import promise_dispatch as dispatch
import self_test_partitions as partitions

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"

ENFORCE_CASES = [
    ("gate-contract.yml", "report", "Enforce", "OVERALL"),
    ("gate-security.yml", "report", "Enforce", "OVERALL"),
    ("gate-sbom.yml", "report", "Enforce", "OVERALL"),
    ("gate-installed-clients.yml", "report", "Enforce", "OVERALL"),
    ("gate-contract-live.yml", "live", "Enforce", "STATUS"),
    ("certification.yml", "report", "Enforce gate result", "OVERALL"),
    ("gate-docs.yml", "report", "Enforce", "OVERALL"),
    ("gate-upgrade.yml", "report", "Enforce", "OVERALL"),
    ("release-train.yml", "report", "Enforce + (TODO) tag RC", "OVERALL"),
    ("gate-evidence.yml", "evidence", "Enforce", "STATUS"),
    ("gate-artifact-consume.yml", "report", "Enforce gate result", "OVERALL"),
]


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _step(name: str, job: str, step_name: str) -> dict:
    steps = _load(name)["jobs"][job]["steps"]
    return next(item for item in steps if item.get("name") == step_name)


def _run_bash(script: str, cwd: Path, extra_env: dict[str, str], tmp_path: Path) -> subprocess.CompletedProcess:
    output = tmp_path / "github-output"
    summary = tmp_path / "github-summary"
    output.touch()
    summary.touch()
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "ENFORCEMENT": "bootstrap",
        "DRY_RUN": "true",
        **extra_env,
    }
    return subprocess.run(["bash", "-c", script], cwd=cwd, env=env, capture_output=True, text=True)


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
@pytest.mark.parametrize("workflow,job,step_name,var", ENFORCE_CASES)
@pytest.mark.parametrize("value,expected", [
    ("pass", 0),
    ("skipped", 1),
    ("blocked", 1),
    ("fail", 1),
    ("", 1),
])
def test_enforce_step_fails_closed_on_non_pass(tmp_path, workflow, job, step_name, var, value, expected):
    step = _step(workflow, job, step_name)
    result = _run_bash(step["run"], tmp_path, {var: value}, tmp_path)
    assert result.returncode == expected, (workflow, var, value, result.stdout, result.stderr)


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
@pytest.mark.parametrize("job_name", ["rest-sdk-api", "breaking-change-suppression", "proto-breaking"])
def test_gate_contract_crash_defaults_fragment_status_to_fail(job_name):
    steps = _load("gate-contract.yml")["jobs"][job_name]["steps"]
    fragment = next(item for item in steps if "gate-fragment" in str(item.get("uses", "")))
    assert fragment["if"] == "always()"
    assert fragment["with"]["status"] == "${{ env.status || 'fail' }}"


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
@pytest.mark.parametrize("roster_result,expect_failure_fragment", [
    ("success", False),
    ("skipped", True),
    ("failure", True),
    ("cancelled", True),
    ("", True),
])
def test_gate_contract_report_records_non_success_mcp_roster_as_fail(tmp_path, roster_result, expect_failure_fragment):
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    for gate in ("contract-proto", "contract-rest-sdk", "contract-suppression"):
        (fragments / f"{gate}.json").write_text(json.dumps({"gate": gate, "status": "pass"}))
    step = _step("gate-contract.yml", "report", "Require every expected gate fragment")
    result = _run_bash(step["run"], tmp_path, {
        "RUN_URL": "https://example.invalid/run/1",
        "MCP_ROSTER_RESULT": roster_result,
    }, tmp_path)
    assert result.returncode == 0, result.stderr
    roster_file = fragments / "contract-mcp-tool-roster.json"
    assert roster_file.exists() is expect_failure_fragment
    if expect_failure_fragment:
        assert json.loads(roster_file.read_text())["status"] == "fail"


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
def test_gate_artifact_consume_skipped_fragment_lowers_overall_status(tmp_path):
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    (fragments / "a.json").write_text(json.dumps({
        "gate": "a", "status": "pass", "source": "registry", "why": "ok",
    }))
    (fragments / "b.json").write_text(json.dumps({
        "gate": "b", "status": "skipped", "source": "registry", "why": "skipped",
    }))
    assemble = _step("gate-artifact-consume.yml", "report", "Assemble gate-report.json")
    result = _run_bash(assemble["run"], tmp_path, {
        "PLATFORM_LABEL": "test",
        "ENFORCEMENT": "bootstrap",
        "RUN_URL": "https://example.invalid/run/1",
    }, tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads((tmp_path / "out/gate-report.json").read_text())
    assert report["overallStatus"] == "skipped"


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
def test_gate_artifact_consume_empty_fragment_fails(tmp_path):
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    (fragments / "empty.json").write_text("")
    assemble = _step("gate-artifact-consume.yml", "report", "Assemble gate-report.json")
    result = _run_bash(assemble["run"], tmp_path, {
        "PLATFORM_LABEL": "test",
        "ENFORCEMENT": "bootstrap",
        "RUN_URL": "https://example.invalid/run/1",
    }, tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads((tmp_path / "out/gate-report.json").read_text())
    assert report["overallStatus"] == "fail"


def test_gate_sbom_is_dispatched_with_lock_digest_not_cron():
    workflow = _load("gate-sbom.yml")
    triggers = workflow.get("on", workflow.get(True))
    assert "schedule" not in triggers
    assert "gate-sbom.yml" in dispatch.DISPATCHED
    assert "gate-sbom.yml" not in dispatch.EXCLUDED
    assert "gate-rc2-aot-regression.yml" in dispatch.EXCLUDED
    assert "gate-rc2-aot-soak.yml" in dispatch.EXCLUDED


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
@pytest.mark.parametrize("outcomes,row_failed,expected", [
    ({"INSTALL": "success", "JOURNEY": "success", "CLIENTS": "success", "LIVE": "success"}, "0", 0),
    ({"INSTALL": "success", "JOURNEY": "skipped", "CLIENTS": "success", "LIVE": "success"}, "0", 1),
    ({"INSTALL": "success", "JOURNEY": "failure", "CLIENTS": "success", "LIVE": "success"}, "0", 1),
    ({"INSTALL": "success", "JOURNEY": "success", "CLIENTS": "success", "LIVE": "success"}, "1", 1),
    ({"INSTALL": "success", "JOURNEY": "success", "CLIENTS": "success", "LIVE": "success"}, "", 1),
])
def test_candidate_round_stack_receipts_fail_on_skip_crash_or_empty(tmp_path, outcomes, row_failed, expected):
    step = _step("candidate-round.yml", "stack-receipts", "Fail if any stack row failed or skipped")
    result = _run_bash(step["run"], tmp_path, {**outcomes, "ROW_FAILED": row_failed}, tmp_path)
    assert result.returncode == expected, result.stderr


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
@pytest.mark.parametrize("promise_failed,expected", [("0", 0), ("1", 1), ("", 1)])
def test_candidate_round_promise_receipts_fail_on_failed_or_empty(tmp_path, promise_failed, expected):
    step = _step("candidate-round.yml", "promise-receipts", "Fail if any promise row failed, skipped, or went missing")
    result = _run_bash(step["run"], tmp_path, {"PROMISE_FAILED": promise_failed}, tmp_path)
    assert result.returncode == expected, result.stderr


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
@pytest.mark.parametrize("case", ["empty", "missing-row", "failed-row", "stack-receipts-skipped", "pass"])
def test_candidate_round_collect_records_promise_failed_flag(tmp_path, case):
    stack_dir = tmp_path / "round/stack-receipts"
    stack_dir.mkdir(parents=True)
    rows = ("install", "journey-installed", "clients-through-waf", "live-regression")
    if case != "empty":
        for row in rows:
            if case == "missing-row" and row == "live-regression":
                continue
            status = "fail" if (case == "failed-row" and row == "install") else "pass"
            (stack_dir / f"{row}.json").write_text(json.dumps({
                "row": row, "status": status, "checks": {"total": 1, "failed": 0 if status == "pass" else 1},
            }))
    step = _step("candidate-round.yml", "promise-receipts", "Write the Runs-Itself receipt and collect every row")
    result = _run_bash(step["run"], tmp_path, {
        "RUNS_ITSELF": "skipped",
        "STACK_TEARDOWN": "success",
        "STACK_RECEIPTS_RESULT": "skipped" if case == "stack-receipts-skipped" else "success",
    }, tmp_path)
    assert result.returncode == 0, result.stderr
    expected = "promise_failed=0\n" if case == "pass" else "promise_failed=1\n"
    assert (tmp_path / "github-output").read_text() == expected


def test_self_test_partitions_removes_obsolete_journey_notset_skip():
    assert not any("test_check_journey_receipts.py" in entry for entry in partitions.ALLOWED_SKIPS)
