"""Tests for the live failure and upgrade case catalogue."""

from __future__ import annotations

from pathlib import Path
import pytest

from tools.live_failure_suite import (
    CASE_SETS,
    CASES,
    CHAOS_TARGET_TAG_KEY,
    GATE_TAG_KEY,
    REQUIRED_ASSERTIONS,
    CaseKind,
    Expectation,
    get_case,
    resolve_cases,
)

EXPECTED_FAILURE_IDS = {
    "ecs_task_kill",
    "database_failover",
    "worker_killed_mid_job",
    "bad_config_push",
    "bad_image_deploy",
    "expired_credential",
}
EXPECTED_UPGRADE_IDS = {
    "upgrade_good_image",
    "upgrade_bad_image",
    "upgrade_good_config",
    "upgrade_bad_config",
}
EXPECTED_FAIL_IDS = {
    "bad_config_push",
    "bad_image_deploy",
    "upgrade_bad_image",
    "upgrade_bad_config",
}
import re

FORBIDDEN_REPO_REF_RE = re.compile(r"honua-io/(?!honua-release\b)[a-z0-9-]+")
AWS_ACCOUNT_ID_RE = re.compile(r"\b[0-9]{12}\b")


def test_catalogue_contains_six_failure_and_four_upgrade_cases():
    failure_ids = {cid for cid, spec in CASES.items() if spec.kind is CaseKind.FAILURE}
    upgrade_ids = {cid for cid, spec in CASES.items() if spec.kind is CaseKind.UPGRADE}
    assert failure_ids == EXPECTED_FAILURE_IDS
    assert upgrade_ids == EXPECTED_UPGRADE_IDS
    assert set(CASE_SETS["all"]) == EXPECTED_FAILURE_IDS | EXPECTED_UPGRADE_IDS


def test_rollback_cases_are_marked_expected_fail():
    marked = {cid for cid, spec in CASES.items() if spec.expectation is Expectation.EXPECTED_FAIL}
    assert marked == EXPECTED_FAIL_IDS
    for cid in EXPECTED_FAIL_IDS:
        assert "rollback_completed" in get_case(cid).pass_rule.extra_assertions
        assert "prior_version_restored" in get_case(cid).pass_rule.extra_assertions


def test_every_case_scopes_targets_and_requires_core_assertions():
    for spec in CASES.values():
        assert spec.injection.target_scope[GATE_TAG_KEY] == "true"
        assert spec.injection.target_scope[CHAOS_TARGET_TAG_KEY] == "true"
        assert spec.pass_rule.max_recovery_seconds > 0
        required = set(spec.pass_rule.required_assertions())
        assert set(REQUIRED_ASSERTIONS) <= required
        assert spec.pass_rule.expected_ops_inbox_kind


def test_resolve_cases_custom_and_invalid():
    picked = resolve_cases("custom", "ecs_task_kill, upgrade_good_image")
    assert [spec.case_id for spec in picked] == ["ecs_task_kill", "upgrade_good_image"]
    with pytest.raises(ValueError):
        resolve_cases("custom", "")
    with pytest.raises(ValueError):
        resolve_cases("custom", "ecs_task_kill,ecs_task_kill")
    with pytest.raises(ValueError):
        resolve_cases("unknown")


def test_suite_source_contains_no_private_repo_refs_or_account_ids():
    root = Path(__file__).resolve().parents[1]
    targets = list((root / "tools" / "live_failure_suite").glob("*.py"))
    targets.append(root / ".github" / "workflows" / "live-failure-suite.yml")
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert not FORBIDDEN_REPO_REF_RE.search(text), f"{path.name} references an external honua-io repo"
        assert not AWS_ACCOUNT_ID_RE.search(text), f"{path.name} contains a 12-digit AWS account ID"
        assert "arn:aws:" not in text, f"{path.name} contains a hardcoded AWS ARN"
