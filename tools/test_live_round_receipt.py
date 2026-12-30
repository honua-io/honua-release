import ast
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import types

import pytest
import yaml

import live_round_receipt as live
import release_promise_v2 as promise

ROOT = Path(__file__).resolve().parents[1]

JUNIT = """<?xml version="1.0"?>
<testsuites><testsuite name="pytest">
  <testcase classname="test_reads" name="test_ok"/>
  <testcase classname="test_writes" name="test_open_finding"><skipped type="pytest.xfail" message="open"/></testcase>
  <testcase classname="test_auth" name="test_broken"><failure message="boom"/></testcase>
  <testcase classname="test_errors" name="test_skipped"><skipped type="pytest.skip" message="no"/></testcase>
</testsuite></testsuites>
"""
LOCK = json.dumps({"components": {}}).encode()


def write(tmp_path, text):
    path = tmp_path / "round.xml"
    path.write_text(text)
    return path


def test_every_case_that_did_not_pass_is_a_failed_check(tmp_path):
    result = live.read_junit(write(tmp_path, JUNIT))
    assert result.counts == {"passed": 1, "failed": 1, "skipped": 1, "xfailed": 1, "missing": 0}
    assert (result.total, result.failed) == (4, 3)
    assert [item["outcome"] for item in result.not_passing] == ["xfailed", "failed", "skipped"]


def test_cases_absent_from_a_partial_report_are_failed_checks(tmp_path):
    junit = write(tmp_path, JUNIT.split("<testcase classname=\"test_writes\"")[0] + "</testsuite></testsuites>")
    result = live.read_junit(junit, expected_cases=71)
    assert (result.total, result.failed, result.counts["missing"]) == (71, 70, 70)


def test_a_report_with_no_cases_is_refused(tmp_path):
    with pytest.raises(ValueError):
        live.read_junit(write(tmp_path, "<testsuites><testsuite/></testsuites>"))


def test_the_receipt_binds_the_candidate_and_fails_on_open_findings(tmp_path):
    from test_release_promise_v2 import LOCK_BYTES, OBSERVED
    result = live.read_junit(write(tmp_path, JUNIT))
    receipt = live.round_receipt(result, LOCK_BYTES, OBSERVED)
    assert receipt["candidateId"] == promise.candidate_id(LOCK_BYTES)
    assert (receipt["row"], receipt["schema"], receipt["status"]) == ("live-regression", promise.RECEIPT_SCHEMA, "fail")
    assert receipt["checks"] == {"total": 4, "failed": 3}
    unbound = live.round_receipt(result, LOCK, {"serverDigest": "sha256:" + "0" * 64})
    assert unbound["status"] == "fail" and unbound["checks"] == {"total": 9, "failed": 8}


def test_an_all_green_round_passes_and_writes_summary_and_receipt(tmp_path):
    from test_release_promise_v2 import LOCK_BYTES, OBSERVED
    junit = write(tmp_path, JUNIT.split("<testcase classname=\"test_writes\"")[0] + "</testsuite></testsuites>")
    lock, observed = tmp_path / "lock.json", tmp_path / "observed.json"
    lock.write_bytes(LOCK_BYTES)
    observed.write_text(json.dumps(OBSERVED))
    live.main(["--junit", str(junit), "--summary", str(tmp_path / "s.json"), "--expected-cases", "1",
               "--platform-lock-file", str(lock),
               "--observed", str(observed), "--out", str(tmp_path / "receipts")])
    receipt = json.loads((tmp_path / "receipts" / "live-regression.json").read_text())
    assert receipt["status"] == "pass" and receipt["checks"] == {"total": 1, "failed": 0}
    assert json.loads((tmp_path / "s.json").read_text())["checks"] == {"total": 1, "failed": 0}


def test_a_green_round_with_mismatched_observed_fails_its_receipt(tmp_path):
    from test_release_promise_v2 import LOCK_BYTES, OBSERVED
    junit = write(tmp_path, JUNIT.split("<testcase classname=\"test_writes\"")[0] + "</testsuite></testsuites>")
    result = live.read_junit(junit, expected_cases=1)
    receipt = live.round_receipt(result, LOCK_BYTES, {**OBSERVED, "serverDigest": "sha256:" + "9" * 64})
    assert receipt["status"] == "fail" and receipt["checks"] == {"total": 2, "failed": 1}


def test_live_round_workflow_keeps_dispatch_and_call_without_schedule():
    workflow = yaml.safe_load((ROOT / ".github/workflows/live-round.yml").read_text(encoding="utf-8"))
    triggers = workflow.get("on") or workflow.get(True)
    assert "schedule" not in triggers
    assert {"workflow_call", "workflow_dispatch"} <= set(triggers)


def test_open_start_datetime_interval_probe_is_not_marked_xfail():
    tree = ast.parse((ROOT / "e2e/live-round/test_errors.py").read_text(encoding="utf-8"))
    funcs = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    target = funcs["test_open_start_datetime_intervals_pass_the_waf"]
    assert not any("xfail" in ast.unparse(decorator) for decorator in target.decorator_list)


def test_live_round_cleanup_unit_tests_run_in_ci(monkeypatch):
    if "requests" not in sys.modules:
        try:
            import requests  # noqa: F401
        except ModuleNotFoundError:
            monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(RequestException=Exception))
            monkeypatch.delitem(sys.modules, "live_stack", raising=False)
    monkeypatch.syspath_prepend(str(ROOT / "e2e/live-round"))
    spec = importlib.util.spec_from_file_location("_live_stack_ci_test", ROOT / "e2e/live-round/test_live_stack.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        module.test_remove_all_deletes_imported_table_in_its_reported_schema()
        module.test_remove_all_defaults_missing_or_empty_schema_to_honua_data_and_reports_errors()
    finally:
        if isinstance(sys.modules.get("requests"), types.SimpleNamespace):
            sys.modules.pop("live_stack", None)


def test_the_round_compiles_the_protos_of_the_lock_and_never_a_typed_in_commit():
    round_workflow = (ROOT / ".github/workflows/live-round.yml").read_text(encoding="utf-8")
    action = (ROOT / ".github/actions/live-round/action.yml").read_text(encoding="utf-8")
    assert not re.search(r"(?<!@)\b[0-9a-f]{40}\b", round_workflow + action)
    called = yaml.safe_load(round_workflow)[True]["workflow_call"]["inputs"]
    assert called["geospatial_grpc_sha"]["required"] is True
    caller = yaml.safe_load((ROOT / ".github/workflows/candidate-round.yml").read_text(encoding="utf-8"))["jobs"]
    assert caller["live-regression"]["with"]["geospatial_grpc_sha"] == "${{ needs.candidate.outputs.geospatial_grpc_sha }}"
    assert caller["candidate"]["outputs"]["geospatial_grpc_sha"] == "${{ steps.lock.outputs.geospatial_grpc_sha }}"


@pytest.mark.parametrize(("commit", "accepted"), [("7" * 40, True), ("", False), ("trunk", False), ("7" * 39, False)])
def test_the_round_refuses_a_missing_or_moving_proto_commit(commit, accepted):
    action = yaml.safe_load((ROOT / ".github/actions/live-round/action.yml").read_text(encoding="utf-8"))
    script = action["runs"]["steps"][0]["run"]
    done = subprocess.run(["bash", "-c", script], env={"GEOSPATIAL_GRPC_SHA": commit, "PATH": "/usr/bin:/bin"},
                          capture_output=True, check=False)
    assert (done.returncode == 0) is accepted
