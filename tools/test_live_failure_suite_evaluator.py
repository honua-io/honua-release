"""Unit tests for fail-closed evaluation and recorded fixtures."""

from __future__ import annotations

import json
from pathlib import Path

from tools.live_failure_suite import OutcomeStatus, evaluate_case, evaluate_suite, get_case, resolve_cases
from tools.live_failure_suite.assertions import load_observations_file, observation_from_dict
from tools.live_failure_suite.cli import main as cli_main

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "live_failure_suite"


def _fail_fixture(name: str):
    data = json.loads((FIXTURES / "fail_closed_cases.json").read_text(encoding="utf-8"))
    return observation_from_dict(data[name])


def test_baseline_fixture_separates_pass_and_expected_fail():
    observations = load_observations_file(FIXTURES / "all_cases_expected_baseline.json")
    summary = evaluate_suite(resolve_cases("all"), observations)
    assert summary.overall == "pass"
    assert summary.exit_code == 0
    assert summary.planned_count == 10
    assert summary.executed_count == 10
    assert summary.counts["pass"] == 6
    assert summary.counts["expected_fail"] == 4
    assert summary.counts["unexpected_fail"] == 0
    assert summary.counts["unexpected_pass"] == 0
    assert summary.counts["skipped"] == 0
    assert summary.counts["missing_assertion"] == 0


def test_zero_cases_planned_or_executed_fails_closed():
    empty_plan = evaluate_suite((), {})
    assert empty_plan.overall == "fail"
    assert empty_plan.exit_code == 1
    assert "zero cases planned" in empty_plan.reasons
    assert "zero cases executed" in empty_plan.reasons

    unexecuted = evaluate_suite(resolve_cases("core"), {})
    assert unexecuted.overall == "fail"
    assert unexecuted.exit_code == 1
    assert unexecuted.executed_count == 0
    assert unexecuted.counts["skipped"] == len(resolve_cases("core"))


def test_skipped_case_fails_closed():
    obs = _fail_fixture("skipped_case")
    summary = evaluate_suite((get_case("ecs_task_kill"),), {"ecs_task_kill": obs})
    assert summary.overall == "fail"
    assert summary.exit_code == 1
    assert summary.counts["skipped"] == 1
    assert summary.results[0].status is OutcomeStatus.SKIPPED


def test_missing_assertion_on_expected_fail_still_fails_closed():
    obs = _fail_fixture("missing_assertion_expected_fail")
    summary = evaluate_suite((get_case("bad_image_deploy"),), {"bad_image_deploy": obs})
    assert summary.overall == "fail"
    assert summary.exit_code == 1
    assert summary.counts["missing_assertion"] == 1
    assert "prior_version_restored" in summary.results[0].missing_assertions


def test_rto_exceeded_data_loss_operator_action_and_missing_inbox():
    cases = (
        ("rto_exceeded", "recovery_time"),
        ("data_loss_mismatch", "data_integrity_probe"),
        ("operator_action_detected", "no_operator_action"),
        ("missing_ops_inbox_entry", "ops_inbox_entry"),
    )
    for fixture_key, failed_assertion in cases:
        obs = _fail_fixture(fixture_key)
        result = evaluate_case(get_case(obs.case_id), obs)
        assert result.status is OutcomeStatus.UNEXPECTED_FAIL
        by_name = {item.name: item for item in result.assertions}
        assert by_name[failed_assertion].executed is True
        assert by_name[failed_assertion].passed is False


def test_non_finite_recovery_time_fails_assertion():
    obs = _fail_fixture("rto_exceeded")
    bad = observation_from_dict({
        "caseId": obs.case_id,
        "executed": True,
        "recoverySeconds": float("nan"),
        "dataProbe": {
            "probeId": "p",
            "expectedChecksum": "sha256:" + "a" * 64,
            "observedChecksum": "sha256:" + "a" * 64,
            "writtenAt": "2026-12-22T00:00:00Z",
            "verifiedAt": "2026-12-22T00:01:00Z",
        },
        "operatorActions": 0,
        "opsInboxEntries": ["task_recovered"],
        "extraChecks": {"desired_count_restored": {"executed": True, "passed": True}},
    })
    result = evaluate_case(get_case("ecs_task_kill"), bad)
    assert result.status is OutcomeStatus.UNEXPECTED_FAIL
    assert result.assertions[0].passed is False


def test_expected_fail_passing_becomes_unexpected_pass_and_fails_closed():
    obs = _fail_fixture("unexpected_pass_bad_image")
    summary = evaluate_suite((get_case("bad_image_deploy"),), {"bad_image_deploy": obs})
    assert summary.overall == "fail"
    assert summary.exit_code == 1
    assert summary.counts["unexpected_pass"] == 1
    assert "update expectation to pass" in summary.results[0].error


def test_cli_evaluate_writes_summary_and_enforces_exit_code(tmp_path):
    baseline = FIXTURES / "all_cases_expected_baseline.json"
    out_ok = tmp_path / "ok"
    assert cli_main([
        "evaluate", "--case-set", "all", "--observations", str(baseline),
        "--out", str(out_ok), "--summary", str(out_ok / "gh-summary.md"),
    ]) == 0
    payload = json.loads((out_ok / "summary.json").read_text(encoding="utf-8"))
    assert payload["overall"] == "pass"
    assert payload["counts"]["expected_fail"] == 4

    out_fail = tmp_path / "fail"
    assert cli_main([
        "evaluate", "--case-set", "custom", "--cases", "ecs_task_kill,bad_image_deploy",
        "--observations", str(baseline), "--out", str(out_fail),
    ]) == 0

    partial_obs = tmp_path / "partial.json"
    partial_obs.write_text(json.dumps({"observations": []}), encoding="utf-8")
    out_empty = tmp_path / "empty"
    assert cli_main([
        "evaluate", "--case-set", "core", "--observations", str(partial_obs),
        "--out", str(out_empty),
    ]) == 1
