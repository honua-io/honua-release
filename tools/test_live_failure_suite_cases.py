"""Tests for the live failure, bake-time probe, and upgrade case catalogue."""

from __future__ import annotations

from pathlib import Path
import re
import threading
from types import SimpleNamespace
import pytest

from tools.live_failure_lab import lab
from tools.live_failure_suite import (
    CASE_SETS,
    CASES,
    CHAOS_TARGET_TAG_KEY,
    GATE_TAG_KEY,
    HIGH_AVAILABILITY_VARIANT_TAG_VALUE,
    REQUIRED_ASSERTIONS,
    STACK_VARIANT_TAG_KEY,
    CaseKind,
    Expectation,
    OutcomeStatus,
    StackVariant,
    get_case,
    resolve_cases,
)
from tools.live_failure_suite.procedures import RolledBackRelease

EXPECTED_FAILURE_IDS = {
    "ecs_task_kill",
    "database_failover",
    "worker_killed_mid_job",
    "bad_config_push",
    "bad_image_deploy",
    "expired_credential",
    "s3_access_denied",
}
EXPECTED_BAKE_PROBE_IDS = {"bake_time_synthetic_probe"}
EXPECTED_UPGRADE_IDS = {
    "upgrade_good_image",
    "upgrade_bad_image",
    "upgrade_good_config",
    "upgrade_bad_config",
    "mixed_load_rolling_update",
}
BAD_RELEASE_ROLLBACK_IDS = {
    "bad_config_push",
    "bad_image_deploy",
    "upgrade_bad_image",
    "upgrade_bad_config",
}

# Rules the server gives the AWS events an install routes to its ops inbox.
SERVER_OPS_FINDING_RULES = {
    "background-job-failed", "cloudwatch-alarm", "ecs-deployment-failed", "ecs-task-crash-loop", "ecs-task-stopped",
    "image-pull-failed", "object-storage-unreachable", "rds-availability", "rds-failover"}
# The notices the installer's watchdog sends about an outage it did not have to act on.
OUTAGE_NOTICES = {
    "watchdog-incident: Watchdog incident: diagnosed:tasks_unhealthy",
    "watchdog-incident: Watchdog incident: diagnosed:deployment_unknown",
    "watchdog-incident: Watchdog incident: recovered"}
DATABASE_NOTICE = "watchdog-incident: Watchdog incident: diagnosed:database_unavailable"

DATABASE_CHECKS = {"self-check-unavailable: sign-in-providers", "self-check-unavailable: sign-in-failures"}

TOLERATED_WATCHDOG_NOTICES = {
    "ecs_task_kill": OUTAGE_NOTICES, "worker_killed_without_warning": OUTAGE_NOTICES,
    "database_failover": OUTAGE_NOTICES | {DATABASE_NOTICE}}

FORBIDDEN_REPO_REF_RE = re.compile(r"honua-io/(?!honua-release\b)[a-z0-9-]+")
AWS_ACCOUNT_ID_RE = re.compile(r"\b[0-9]{12}\b")
FORBIDDEN_TERMS_RE = re.compile(
    r"\b(?:warm-test|always-on|canary|blue-green|blue_green|sidecar|network_partition)\b",
    re.IGNORECASE,
)


def test_catalogue_contains_seven_failure_bake_probe_and_five_upgrade_cases():
    failure_ids = {cid for cid, spec in CASES.items() if spec.kind is CaseKind.FAILURE}
    bake_probe_ids = {cid for cid, spec in CASES.items() if spec.kind is CaseKind.BAKE_PROBE}
    upgrade_ids = {cid for cid, spec in CASES.items() if spec.kind is CaseKind.UPGRADE}
    assert failure_ids == EXPECTED_FAILURE_IDS | set(CASE_SETS["hard-kill"])
    assert CASE_SETS["hard-kill"] == ("worker_killed_without_warning",)
    assert bake_probe_ids == EXPECTED_BAKE_PROBE_IDS
    assert upgrade_ids == EXPECTED_UPGRADE_IDS
    assert set(CASE_SETS["all"]) == EXPECTED_FAILURE_IDS | EXPECTED_BAKE_PROBE_IDS | EXPECTED_UPGRADE_IDS
    assert set(CASE_SETS["bake_probe"]) == EXPECTED_BAKE_PROBE_IDS


def test_database_failover_requires_high_availability_variant():
    spec = get_case("database_failover")
    assert spec.required_stack_variant is StackVariant.HIGH_AVAILABILITY
    assert spec.injection.target_scope[STACK_VARIANT_TAG_KEY] == HIGH_AVAILABILITY_VARIANT_TAG_VALUE
    assert spec.injection.parameters["forceFailover"] is True
    assert "multi_az_failover_verified" in spec.pass_rule.extra_assertions


def test_bake_time_synthetic_probe_targets_rolling_deploy():
    spec = get_case("bake_time_synthetic_probe")
    assert spec.expectation is Expectation.PASS
    assert spec.injection.parameters["deploymentStrategy"] == "rolling"
    assert spec.injection.parameters["parameterKey"] == "QualificationFault"
    assert spec.injection.parameters["parameterValue"] == "ServeErrors"
    assert set(spec.pass_rule.extra_assertions) == {
        "pre_deploy_alarms_clear",
        "release_rolled_back",
        "post_rollout_error_injected",
        "synthetic_probe_active",
        "alarm_fired_during_bake",
    }


def test_rollback_cases_expect_pass_within_recovery_limit():
    marked = {cid for cid, spec in CASES.items() if spec.expectation is Expectation.EXPECTED_FAIL}
    assert marked == set()
    for cid in BAD_RELEASE_ROLLBACK_IDS:
        spec = get_case(cid)
        assert spec.expectation is Expectation.PASS
        assert "rollback_completed" in spec.pass_rule.extra_assertions
        assert "prior_version_restored" in spec.pass_rule.extra_assertions
        assert spec.pass_rule.expected_failure_assertions == ()
        assert spec.pass_rule.required_failure_assertions == ()
        assert spec.expectation_note == ""


@pytest.mark.parametrize("case_id", sorted(BAD_RELEASE_ROLLBACK_IDS))
def test_bad_release_stack_rollback_passes_within_limit(case_id):
    summary = lab().run(case_id)
    assert summary.overall == "pass"
    assert summary.results[0].status is OutcomeStatus.PASS
    by_name = {item.name: item for item in summary.results[0].assertions}
    assert by_name["rollback_completed"].passed is True
    assert by_name["prior_version_restored"].passed is True
    assert by_name["recovery_time"].passed is True


@pytest.mark.parametrize("case_id", sorted(BAD_RELEASE_ROLLBACK_IDS))
def test_bad_release_stack_rollback_exceeding_limit_fails_suite(case_id):
    subject = lab()
    roll_back = subject.aws.updates._roll_back
    subject.aws.updates._roll_back = lambda prior, finding: subject.world.time.after(
        300, lambda: roll_back(prior, finding))
    summary = subject.run(case_id)
    assert summary.overall == "fail"
    assert summary.results[0].status is OutcomeStatus.UNEXPECTED_FAIL
    assert "RTO exceeded" in summary.results[0].error


def _rollback_procedure(ended: bool, task_def: str, problems: list[str]) -> RolledBackRelease:
    stack = SimpleNamespace(service=lambda: {"taskDefinition": task_def}, health_problems=lambda: problems)
    proc = object.__new__(RolledBackRelease)
    proc.prior_task = "arn:task:1"
    proc.harness = SimpleNamespace(stack=stack)
    proc.changes = SimpleNamespace(ended_as=lambda expected: ended and expected == "UPDATE_ROLLBACK_COMPLETE")
    proc.released_task = lambda: "arn:task:2"
    return proc


def test_bad_release_rollback_check_fails_when_prior_task_is_unhealthy_or_not_restored():
    healthy = _rollback_procedure(True, "arn:task:1", []).checks()
    assert healthy["rollback_completed"]["passed"] is True
    assert healthy["prior_version_restored"]["passed"] is True

    wrong_task = _rollback_procedure(True, "arn:task:2", []).checks()
    assert wrong_task["rollback_completed"]["passed"] is False
    assert wrong_task["prior_version_restored"]["passed"] is False
    assert "previous task definition" in wrong_task["rollback_completed"]["detail"]

    unhealthy = _rollback_procedure(True, "arn:task:1", ["service runs 0 of 1 tasks"]).checks()
    assert unhealthy["rollback_completed"]["passed"] is False
    assert unhealthy["prior_version_restored"]["passed"] is False
    assert "service runs 0 of 1 tasks" in unhealthy["rollback_completed"]["detail"]

    not_rolled_back = _rollback_procedure(False, "arn:task:1", []).checks()
    assert not_rolled_back["rollback_completed"]["passed"] is False
    assert not_rolled_back["prior_version_restored"]["passed"] is True


def test_every_case_scopes_targets_and_requires_core_assertions():
    for spec in CASES.values():
        assert spec.injection.target_scope[GATE_TAG_KEY] == "true"
        assert spec.injection.target_scope[CHAOS_TARGET_TAG_KEY] == "true"
        assert spec.pass_rule.max_recovery_seconds > 0
        required = set(spec.pass_rule.required_assertions())
        assert set(REQUIRED_ASSERTIONS) <= required
        inbox_kinds = {spec.pass_rule.expected_ops_inbox_kind, *spec.pass_rule.tolerated_ops_inbox_kinds} - {None}
        watchdog_kinds = {kind for kind in inbox_kinds if kind.startswith("watchdog-incident")}
        self_check_kinds = {kind for kind in inbox_kinds if kind.startswith("self-check-unavailable")}
        assert self_check_kinds == (DATABASE_CHECKS if spec.case_id == "database_failover" else set())
        assert inbox_kinds - watchdog_kinds - self_check_kinds <= SERVER_OPS_FINDING_RULES
        assert watchdog_kinds == TOLERATED_WATCHDOG_NOTICES.get(spec.case_id, set())


@pytest.mark.parametrize(("case_id", "measured_seconds"), [
    ("ecs_task_kill", 121.4),
    ("bake_time_synthetic_probe", 555.2),
    ("upgrade_good_config", 526.6),
])
def test_a_limit_is_a_quarter_to_a_half_above_the_time_a_live_run_measured(case_id, measured_seconds):
    rule = get_case(case_id).pass_rule
    assert 1.25 * measured_seconds <= rule.max_recovery_seconds <= 1.5 * measured_seconds
    assert not rule.limit_is_provisional


def test_the_limits_set_without_a_measurement_are_provisional():
    provisional = {cid: spec.pass_rule.max_recovery_seconds
                   for cid, spec in CASES.items() if spec.pass_rule.limit_is_provisional}
    assert provisional == {
        "expired_credential": 600.0,
        "s3_access_denied": 300.0,
        "upgrade_good_image": 720.0,
        "mixed_load_rolling_update": 720.0,
    }


def test_mixed_load_rolling_update_is_registered_with_bounded_load_and_scaling_assertions():
    spec = get_case("mixed_load_rolling_update")
    assert spec.kind is CaseKind.UPGRADE
    assert spec.expectation is Expectation.PASS
    assert spec.required_stack_variant is StackVariant.STANDARD
    assert spec.injection.target_scope[STACK_VARIANT_TAG_KEY] == StackVariant.STANDARD.value
    assert CASE_SETS["load"] == ("mixed_load_rolling_update",)
    assert "mixed_load_rolling_update" not in CASE_SETS["upgrade"]
    params = spec.injection.parameters
    assert params["changeKind"] == "rolling_load_config"
    assert params["concurrency"] > 1
    assert params["readsPerWrite"] >= 1
    assert params["requestsPerTargetPerMinute"] > 600
    assert 0 < params["scaleInRequestsPerTargetPerMinute"] < 540
    assert 0.0 <= params["maxErrorRate"] <= 0.001
    assert set(spec.pass_rule.extra_assertions) == {
        "scaled_out_under_load",
        "rolling_update_under_load",
        "scaled_in_after_load",
        "load_error_rate_bounded",
        "database_connections_healthy",
    }


def test_mixed_load_rolling_update_scales_out_updates_under_load_and_scales_in():
    subject = lab()
    overlap = threading.Barrier(2, timeout=2.0)
    overlapping_seen = threading.Event()
    original_send = subject.service.send

    def barrier_on_first_load_reads(method, url, **options):
        if not overlapping_seen.is_set() and method == "GET" and options.get("params") == {"limit": 1}:
            try:
                overlap.wait()
                overlapping_seen.set()
            except threading.BrokenBarrierError:
                pass
        return original_send(method, url, **options)

    subject.service.send = barrier_on_first_load_reads
    summary = subject.run("mixed_load_rolling_update")
    assert summary.overall == "pass", [item.error for item in summary.results]
    assert overlapping_seen.is_set(), "load reads never overlapped in flight"
    [result] = summary.results
    assert result.status is OutcomeStatus.PASS
    by_name = {item.name: item for item in result.assertions}
    assert by_name["scaled_out_under_load"].measured == {"baseline": 1, "peak": 2}
    assert by_name["rolling_update_under_load"].passed is True
    assert by_name["scaled_in_after_load"].passed is True
    assert by_name["load_error_rate_bounded"].passed is True
    measured = by_name["load_error_rate_bounded"].measured
    assert measured["reads"] > 0 and measured["writes"] > 0 and measured["errorRate"] == 0.0
    assert measured["updateSent"] > 0 and measured["updateErrorRate"] == 0.0
    assert measured["scaleInSent"] > 0 and measured["scaleInErrorRate"] == 0.0
    assert measured["verifiedWrites"] > 0 and measured["lostWrites"] == 0 and measured["peakInFlight"] >= 2
    assert by_name["database_connections_healthy"].passed is True
    assert result.recovery_seconds is not None and result.recovery_seconds < 180.0
    assert result.notes["timeline"]["firstNewHealthyTask"]["secondsSinceExecuted"] > 0


def test_resolve_cases_custom_and_invalid():
    picked = resolve_cases("custom", "ecs_task_kill, upgrade_good_image")
    assert [spec.case_id for spec in picked] == ["ecs_task_kill", "upgrade_good_image"]
    with pytest.raises(ValueError):
        resolve_cases("custom", "")
    with pytest.raises(ValueError):
        resolve_cases("custom", "ecs_task_kill,ecs_task_kill")
    with pytest.raises(ValueError):
        resolve_cases("unknown")


def test_suite_source_contains_no_private_repo_refs_account_ids_or_superseded_terms():
    root = Path(__file__).resolve().parents[1]
    targets = list((root / "tools" / "live_failure_suite").glob("*.py"))
    targets.append(root / ".github" / "workflows" / "live-failure-suite.yml")
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert not FORBIDDEN_REPO_REF_RE.search(text), f"{path.name} references an external honua-io repo"
        assert not AWS_ACCOUNT_ID_RE.search(text), f"{path.name} contains a 12-digit AWS account ID"
        assert "arn:aws:" not in text, f"{path.name} contains a hardcoded AWS ARN"
        assert not FORBIDDEN_TERMS_RE.search(text), f"{path.name} contains superseded term"
