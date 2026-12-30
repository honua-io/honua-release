"""Unit tests for fail-closed evaluation and recorded fixtures."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import pytest

from tools.live_failure_suite import Expectation, OutcomeStatus, evaluate_case, evaluate_suite, get_case, resolve_cases
from tools.live_failure_suite.assertions import load_observations_file, observation_from_dict
from tools.live_failure_lab import shown
from tools.live_failure_suite.cli import main as cli_main

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "live_failure_suite"


RUN_SCOPE = ("--stack-name", "honua-gate-7", "--run-started-at", "2026-12-22T00:00:00Z")


def _fail_fixture(name: str):
    data = json.loads((FIXTURES / "fail_closed_cases.json").read_text(encoding="utf-8"))
    return observation_from_dict(data[name])


def _expected_fail_spec():
    base = get_case("bad_image_deploy")
    rule = replace(base.pass_rule, expected_failure_assertions=("rollback_completed",),
                   required_failure_assertions=("rollback_completed",))
    return replace(base, expectation=Expectation.EXPECTED_FAIL, pass_rule=rule)


def test_baseline_fixture_passes_all_cases():
    observations = load_observations_file(FIXTURES / "all_cases_expected_baseline.json")
    summary = evaluate_suite(resolve_cases("all"), observations)
    assert summary.overall == "pass"
    assert summary.exit_code == 0
    assert summary.planned_count == 13
    assert summary.executed_count == 13
    assert summary.counts["pass"] == 13
    assert summary.counts["expected_fail"] == 0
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
    summary = evaluate_suite((_expected_fail_spec(),), {"bad_image_deploy": obs})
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
        "causeEvidence": shown("ecs_task_kill"),
        "opsInboxEntries": ["task_recovered"],
        "extraChecks": {"desired_count_restored": {"executed": True, "passed": True}},
    })
    result = evaluate_case(get_case("ecs_task_kill"), bad)
    assert result.status is OutcomeStatus.UNEXPECTED_FAIL
    assert result.assertions[0].passed is False


def test_expected_fail_passing_becomes_unexpected_pass_and_fails_closed():
    obs = _fail_fixture("unexpected_pass_bad_image")
    summary = evaluate_suite((_expected_fail_spec(),), {"bad_image_deploy": obs})
    assert summary.overall == "fail"
    assert summary.exit_code == 1
    assert summary.counts["unexpected_pass"] == 1
    assert "update expectation to pass" in summary.results[0].error


def test_bake_probe_alarm_missed_and_missing_assertion_fail_closed():
    missed = _fail_fixture("bake_alarm_missed")
    missed_result = evaluate_case(get_case("bake_time_synthetic_probe"), missed)
    assert missed_result.status is OutcomeStatus.UNEXPECTED_FAIL
    by_name = {item.name: item for item in missed_result.assertions}
    assert by_name["alarm_fired_during_bake"].passed is False

    missing = _fail_fixture("bake_probe_missing_assertion")
    missing_summary = evaluate_suite((get_case("bake_time_synthetic_probe"),), {"bake_time_synthetic_probe": missing})
    assert missing_summary.overall == "fail"
    assert missing_summary.exit_code == 1
    assert missing_summary.counts["missing_assertion"] == 1
    assert "synthetic_probe_active" in missing_summary.results[0].missing_assertions


def test_cli_plan_enforces_ha_variant_and_emits_ephemeral_metadata(tmp_path):
    assert cli_main([
        "plan", "--stack-name", "honua-gate-7", "--stack-variant", "standard",
        "--case-set", "core", "--out", str(tmp_path / "blocked"),
    ]) == 1
    assert cli_main([
        "plan", "--stack-name", "honua-gate-7", "--stack-variant", "standard",
        "--case-set", "custom", "--cases", "ecs_task_kill,bake_time_synthetic_probe",
        "--out", str(tmp_path / "standard"),
    ]) == 0
    std_plan = json.loads((tmp_path / "standard" / "plan.json").read_text(encoding="utf-8"))
    assert std_plan["lifecycleMode"] == "ephemeral"
    assert std_plan["monthlyBudgetLimitUsd"] == 150
    assert std_plan["deploymentStrategy"] == "rolling"

    assert cli_main([
        "plan", "--stack-name", "honua-gate-7", "--stack-variant", "high-availability",
        "--case-set", "load", "--out", str(tmp_path / "blocked-load"),
    ]) == 1
    assert cli_main([
        "plan", "--stack-name", "honua-gate-7", "--stack-variant", "high-availability",
        "--case-set", "all", "--out", str(tmp_path / "blocked-all"),
        "--good-image-uri", f"registry/server@sha256:{'a' * 64}", "--bad-image-uri", f"registry/server@sha256:{'b' * 64}",
    ]) == 1
    assert cli_main([
        "plan", "--stack-name", "honua-gate-7", "--stack-variant", "high-availability",
        "--case-set", "core", "--out", str(tmp_path / "ha"),
        "--good-image-uri", f"registry/server@sha256:{'a' * 64}",
    ]) == 0
    ha_plan = json.loads((tmp_path / "ha" / "plan.json").read_text(encoding="utf-8"))
    assert ha_plan["stackVariant"] == "high-availability"
    assert ha_plan["plannedCount"] == 7
    assert cli_main([
        "plan", "--stack-name", "honua-gate-7", "--stack-variant", "standard",
        "--case-set", "load", "--out", str(tmp_path / "load"),
    ]) == 0
    load_plan = json.loads((tmp_path / "load" / "plan.json").read_text(encoding="utf-8"))
    assert load_plan["stackVariant"] == "standard"
    assert load_plan["plannedCount"] == 1
    assert cli_main([
        "plan", "--stack-name", "honua-gate-7", "--stack-variant", "standard",
        "--case-set", "storage", "--out", str(tmp_path / "storage"),
    ]) == 0
    storage_plan = json.loads((tmp_path / "storage" / "plan.json").read_text(encoding="utf-8"))
    assert storage_plan["stackVariant"] == "standard"
    assert storage_plan["plannedCount"] == 1


def test_cli_evaluate_writes_summary_and_enforces_exit_code(tmp_path):
    baseline = FIXTURES / "all_cases_expected_baseline.json"
    out_ok = tmp_path / "ok"
    assert cli_main([
        "evaluate", *RUN_SCOPE, "--case-set", "all", "--observations", str(baseline),
        "--out", str(out_ok), "--summary", str(out_ok / "gh-summary.md"),
    ]) == 0
    payload = json.loads((out_ok / "summary.json").read_text(encoding="utf-8"))
    assert payload["overall"] == "pass"
    assert payload["counts"]["pass"] == 13
    assert payload["counts"]["expected_fail"] == 0

    out_fail = tmp_path / "fail"
    assert cli_main([
        "evaluate", *RUN_SCOPE, "--case-set", "custom", "--cases", "ecs_task_kill,bad_image_deploy",
        "--observations", str(baseline), "--out", str(out_fail),
    ]) == 1
    unplanned = json.loads((out_fail / "summary.json").read_text(encoding="utf-8"))
    assert any(reason.startswith("observations for unplanned cases") for reason in unplanned["reasons"])

    partial_obs = tmp_path / "partial.json"
    partial_obs.write_text(json.dumps({"observations": []}), encoding="utf-8")
    out_empty = tmp_path / "empty"
    assert cli_main([
        "evaluate", *RUN_SCOPE, "--case-set", "core", "--observations", str(partial_obs),
        "--out", str(out_empty),
    ]) == 1


def test_unrelated_failure_on_expected_fail_case_is_unexpected_fail():
    obs = observation_from_dict({
        "caseId": "bad_image_deploy",
        "executed": True,
        "recoverySeconds": 180.0,
        "dataProbe": {
            "probeId": "probe-mismatch",
            "expectedChecksum": "sha256:" + "e" * 64,
            "observedChecksum": "sha256:" + "0" * 64,
            "writtenAt": "2026-12-22T00:00:00Z",
            "verifiedAt": "2026-12-22T00:03:00Z",
        },
        "operatorActions": 0,
        "causeEvidence": shown("bad_image_deploy"),
        "opsInboxEntries": ["deploy_rolled_back"],
        "extraChecks": {
            "rollback_completed": {"executed": True, "passed": True},
            "prior_version_restored": {"executed": True, "passed": True},
        },
    })
    result = evaluate_case(_expected_fail_spec(), obs)
    assert result.status is OutcomeStatus.UNEXPECTED_FAIL


def test_isolated_ops_inbox_failure_on_rollback_case_is_unexpected_fail():
    obs = observation_from_dict({
        "caseId": "bad_image_deploy",
        "executed": True,
        "recoverySeconds": 180.0,
        "dataProbe": {
            "probeId": "probe-inbox-only",
            "expectedChecksum": "sha256:" + "e" * 64,
            "observedChecksum": "sha256:" + "e" * 64,
            "writtenAt": "2026-12-22T00:00:00Z",
            "verifiedAt": "2026-12-22T00:03:00Z",
        },
        "operatorActions": 0,
        "causeEvidence": shown("bad_image_deploy"),
        "opsInboxEntries": [],
        "extraChecks": {
            "rollback_completed": {"executed": True, "passed": True},
            "prior_version_restored": {"executed": True, "passed": True},
        },
    })
    result = evaluate_case(get_case("bad_image_deploy"), obs)
    assert result.status is OutcomeStatus.UNEXPECTED_FAIL


def test_observation_error_fails_even_when_assertions_pass():
    obs = observation_from_dict({
        "caseId": "ecs_task_kill",
        "executed": True,
        "recoverySeconds": 30.0,
        "dataProbe": {
            "probeId": "probe-err",
            "expectedChecksum": "sha256:" + "a" * 64,
            "observedChecksum": "sha256:" + "a" * 64,
            "writtenAt": "2026-12-22T00:00:00Z",
            "verifiedAt": "2026-12-22T00:00:30Z",
        },
        "operatorActions": 0,
        "opsInboxEntries": ["task_recovered"],
        "extraChecks": {"desired_count_restored": {"executed": True, "passed": True}},
        "error": "fis stop-experiment failed",
    })
    result = evaluate_case(get_case("ecs_task_kill"), obs)
    assert result.status is OutcomeStatus.UNEXPECTED_FAIL
    assert "fis stop-experiment failed" in result.error


def test_null_or_empty_probe_checksums_are_rejected():
    for bad_expected, bad_observed in ((None, None), ("", ""), ("sha256:aa", None)):
        with pytest.raises(ValueError):
            observation_from_dict({
                "caseId": "ecs_task_kill",
                "executed": True,
                "dataProbe": {
                    "probeId": "p-null",
                    "expectedChecksum": bad_expected,
                    "observedChecksum": bad_observed,
                },
            })


def test_cli_redacts_markdown_and_step_summary(tmp_path):
    obs_path = tmp_path / "obs.json"
    obs_path.write_text(json.dumps({
        "observations": [{
            "caseId": "ecs_task_kill",
            "executed": True,
                "stackName": "honua-gate-7",
                "startedAt": "2026-12-22T00:00:10Z",
            "recoverySeconds": 30.0,
            "dataProbe": {
                "probeId": "probe-red",
                "expectedChecksum": "sha256:" + "a" * 64,
                "observedChecksum": "sha256:" + "a" * 64,
                "writtenAt": "2026-12-22T00:00:00Z",
                "verifiedAt": "2026-12-22T00:00:30Z",
            },
            "operatorActions": 0,
            "causeEvidence": shown("ecs_task_kill"),
            "opsInboxEntries": ["task_recovered"],
            "extraChecks": {
                "desired_count_restored": {
                    "executed": True,
                    "passed": False,
                    "detail": "cluster arn:aws:ecs:us-east-1:000000000000:cluster/demo 000000000000",
                }
            },
        }]
    }), encoding="utf-8")
    out_dir = tmp_path / "out"
    gh_summary = tmp_path / "gh-summary.md"
    assert cli_main([
        "evaluate", *RUN_SCOPE, "--case-set", "custom", "--cases", "ecs_task_kill",
        "--observations", str(obs_path), "--out", str(out_dir), "--summary", str(gh_summary),
    ]) == 1
    for path in (out_dir / "summary.md", gh_summary):
        text = path.read_text(encoding="utf-8")
        assert "000000000000" not in text
        assert "arn:aws:" not in text
        assert "<redacted>" in text


def _baseline_observation(case_id: str) -> dict:
    data = json.loads((FIXTURES / "all_cases_expected_baseline.json").read_text(encoding="utf-8"))
    return next(item for item in data["observations"] if item["caseId"] == case_id)


def _status(raw: dict) -> OutcomeStatus:
    return evaluate_case(get_case(raw["caseId"]), observation_from_dict(raw)).status


@pytest.mark.parametrize("probe_times", [
    {"writtenAt": "2026-12-22T00:00:11Z"},
    {"lastAcknowledgedAt": "2026-12-22T00:00:09Z"},
    {"verifiedAt": "2026-12-22T00:00:40Z"},
    {"writtenAt": ""},
    {"lastAcknowledgedAt": "not-a-time"},
    {"verifiedAt": "2026-12-22T00:10:00"},
])
def test_data_probe_must_span_the_fault_and_be_verified_after_recovery(probe_times):
    raw = _baseline_observation("ecs_task_kill")
    assert _status(raw) is OutcomeStatus.PASS
    raw["dataProbe"].update(probe_times)
    assert _status(raw) is OutcomeStatus.UNEXPECTED_FAIL


def test_missing_fault_start_fails_the_data_probe():
    raw = _baseline_observation("ecs_task_kill")
    del raw["startedAt"]
    assert _status(raw) is OutcomeStatus.UNEXPECTED_FAIL


def test_unexpected_inbox_entry_fails_a_case_that_should_stay_quiet():
    raw = _baseline_observation("worker_killed_mid_job")
    raw["opsInboxEntries"] = ["cloudwatch-alarm"]
    assert _status(raw) is OutcomeStatus.PASS
    raw["opsInboxEntries"] = ["cloudwatch-alarm", "gp-queue-depth"]
    assert _status(raw) is OutcomeStatus.UNEXPECTED_FAIL


def test_expected_fail_covers_only_declared_failure_assertions():
    spec = _expected_fail_spec()
    raw = _baseline_observation("bad_image_deploy")
    raw["extraChecks"]["rollback_completed"]["passed"] = False
    assert evaluate_case(spec, observation_from_dict(raw)).status is OutcomeStatus.EXPECTED_FAIL
    raw["extraChecks"]["prior_version_restored"]["passed"] = False
    assert evaluate_case(spec, observation_from_dict(raw)).status is OutcomeStatus.UNEXPECTED_FAIL


@pytest.mark.parametrize("case_id", ["bad_config_push", "bad_image_deploy", "upgrade_bad_image", "upgrade_bad_config"])
def test_bad_release_stack_rollback_passes_within_limit_and_fails_when_slow(case_id):
    spec = get_case(case_id)
    within = _baseline_observation(case_id)
    within["recoverySeconds"] = spec.pass_rule.max_recovery_seconds
    passed = evaluate_suite((spec,), {case_id: observation_from_dict(within)})
    assert passed.overall == "pass" and passed.results[0].status is OutcomeStatus.PASS

    for rollback_ok in (True, False):
        slow = _baseline_observation(case_id)
        slow["extraChecks"]["rollback_completed"]["passed"] = rollback_ok
        slow["recoverySeconds"] = spec.pass_rule.max_recovery_seconds + 60.0
        slow["dataProbe"]["verifiedAt"] = slow["endedAt"] = "2026-12-22T02:00:00Z"
        failed = evaluate_suite((spec,), {case_id: observation_from_dict(slow)})
        assert failed.overall == "fail" and failed.results[0].status is OutcomeStatus.UNEXPECTED_FAIL
        assert {item.name: item.passed for item in failed.results[0].assertions}["recovery_time"] is False


@pytest.mark.parametrize("recovery", [-1, 0, float("nan"), float("inf"), "420", True])
def test_expected_fail_needs_a_real_recovery_measurement(recovery):
    raw = _baseline_observation("bad_config_push")
    raw["recoverySeconds"] = recovery
    assert _status(raw) is OutcomeStatus.UNEXPECTED_FAIL


def test_case_that_ends_before_its_probe_is_verified_fails():
    raw = _baseline_observation("ecs_task_kill")
    raw["endedAt"] = "2026-12-22T00:00:05Z"
    assert _status(raw) is OutcomeStatus.UNEXPECTED_FAIL


@pytest.mark.parametrize("scope", [
    ("--stack-name", "honua-gate-8", "--run-started-at", "2026-12-22T00:00:00Z"),
    ("--stack-name", "honua-gate-7", "--run-started-at", "2026-12-23T00:00:00Z"),
    ("--stack-name", "honua-gate-7", "--run-started-at", "yesterday"),
])
def test_evaluate_refuses_observations_from_another_stack_or_run(tmp_path, scope):
    baseline = FIXTURES / "all_cases_expected_baseline.json"
    assert cli_main([
        "evaluate", *scope, "--case-set", "all", "--observations", str(baseline), "--out", str(tmp_path),
    ]) == 1
    assert not (tmp_path / "summary.json").exists()
