"""Regression tests for the S3 access-denial live failure case, guards, and fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.live_failure_fake_service import Answer
from tools.live_failure_fakes import ACCOUNT, INSTALL_RESOURCES, STACK_ID, STACK_NAME, STORAGE_BUCKET
from tools.live_failure_lab import HA, STANDARD, lab, red
from tools.live_failure_suite import (
    CASE_SETS,
    CaseKind,
    OutcomeStatus,
    evaluate_case,
    evaluate_suite,
    get_case,
)
from tools.live_failure_suite.assertions import load_observations_file, observation_from_dict
from tools.live_failure_suite.injectors import (
    S3_DENY_STATEMENT_SID,
    InjectionGuardError,
    StorageTarget,
    build_s3_deny_policy,
    resolve_storage_target,
    strip_s3_deny_policy,
    validate_s3_deny_policy,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "live_failure_suite"
TASK_ROLE = f"arn:aws:iam::{ACCOUNT}:role/{STACK_NAME}-task-role"


def _task_definition(bucket: str = STORAGE_BUCKET, role: str = TASK_ROLE, prefix: str = "") -> dict:
    env = [{"name": "FileStorage__AwsS3__BucketName", "value": bucket}] if bucket else []
    if prefix:
        env.append({"name": "FileStorage__AwsS3__KeyPrefix", "value": prefix})
    return {
        "taskRoleArn": role,
        "containerDefinitions": [{"name": "honua", "environment": env}],
    }


def _fail_fixture(name: str):
    data = json.loads((FIXTURES / "fail_closed_cases.json").read_text(encoding="utf-8"))
    return observation_from_dict(data[name])


def test_s3_access_denied_is_registered_in_catalogue_and_release_gates():
    spec = get_case("s3_access_denied")
    assert spec.kind is CaseKind.FAILURE
    assert spec.pass_rule.expected_ops_inbox_kind == "object-storage-unreachable"
    assert set(spec.pass_rule.extra_assertions) == {
        "storage_error_retryable",
        "retry_upload_succeeded",
        "no_storage_orphans",
    }
    for group in ("failure", "core", "all"):
        assert "s3_access_denied" in CASE_SETS[group]
    plan = json.loads((ROOT / "certification" / "release-gates.v1.json").read_text(encoding="utf-8"))
    runs_itself = next(item for item in plan["gates"] if item["id"] == "runs-itself")
    assert {"id": "s3_access_denied", "producer": "live-failure-suite"} in runs_itself["cases"]


@pytest.mark.parametrize("variant", [STANDARD, HA])
def test_s3_access_denied_passes_and_cleans_up_on_standard_and_ha(variant):
    subject = lab(variant)
    summary = subject.run("s3_access_denied")
    assert summary.overall == "pass", [(item.case_id, item.error) for item in summary.results]
    assert summary.results[0].status is OutcomeStatus.PASS
    by_name = {item.name: item for item in summary.results[0].assertions}
    for name in (
        "storage_error_retryable",
        "retry_upload_succeeded",
        "no_storage_orphans",
        "ops_inbox_entry",
        "no_operator_action",
        "cause_evidence",
    ):
        assert by_name[name].passed is True
    assert subject.world.bucket_policy is None
    assert not any("part-" in key for key in subject.world.s3_objects)
    aborted = [sid.replace("-", "") for sid, info in subject.service.upload_sessions.items() if info["state"] == "Aborted"]
    assert len(aborted) == 1
    assert not any(aborted[0] in key for key in subject.world.s3_objects)
    assert subject.world.s3_multipart_uploads == {}


def test_s3_access_denied_preserves_existing_bucket_policy_statements():
    prior = {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "TlsOnly",
            "Effect": "Deny",
            "Principal": "*",
            "Action": "s3:*",
            "Resource": f"arn:aws:s3:::{STORAGE_BUCKET}/*",
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
        }],
    }
    subject = lab()
    subject.world.bucket_policy = json.loads(json.dumps(prior))
    assert subject.run("s3_access_denied").overall == "pass"
    assert subject.world.bucket_policy == prior


def test_s3_access_denied_fails_when_alert_detection_misses():
    subject = lab()
    subject.world.detect_s3_outage = False
    red(subject.run("s3_access_denied"), "object-storage-unreachable")
    assert subject.world.bucket_policy is None


@pytest.mark.parametrize("bad_answer", [
    Answer(500, {"title": "Internal Server Error"}),
    Answer(503, {"code": "upload.storage_unavailable", "detail": "Storage unavailable"}),
    Answer(503, {"code": "upload.storage_unavailable", "detail": f"denied on {STORAGE_BUCKET}"}, {"Retry-After": "5"}),
    Answer(503, {"code": "upload.storage_unavailable", "detail": f"account {ACCOUNT}"}, {"Retry-After": "5"}),
])
def test_s3_access_denied_fails_when_error_is_not_retryable_or_leaks_details(bad_answer):
    subject = lab()
    subject.service.s3_outage_answer = bad_answer
    red(subject.run("s3_access_denied"), "storage_error_retryable")
    assert subject.world.bucket_policy is None


def test_s3_access_denied_fails_when_retry_upload_never_recovers():
    subject = lab()
    subject.service.s3_retry_always_fails = True
    red(subject.run("s3_access_denied"), "timed out waiting for the install to recover")
    assert subject.world.bucket_policy is None


@pytest.mark.parametrize("leak_mode", ["object", "multipart"])
def test_s3_access_denied_fails_when_orphans_remain_after_cleanup(leak_mode):
    subject = lab()
    if leak_mode == "object":
        subject.service.leak_s3_orphan_object = True
    else:
        subject.service.leak_s3_multipart_upload = True
    red(subject.run("s3_access_denied"), "no_storage_orphans")
    assert subject.world.bucket_policy is None


def test_s3_access_denied_restores_bucket_policy_even_on_mid_case_error():
    prior = {
        "Version": "2012-10-17",
        "Statement": [{"Sid": "ExistingRule", "Effect": "Deny", "Principal": "*", "Action": "s3:*", "Resource": "*"}],
    }
    subject = lab()
    subject.world.bucket_policy = json.loads(json.dumps(prior))
    upload_part = subject.service._upload_part

    def explode_during_fault(session_id, part_number, options):
        if subject.world.s3_denied:
            raise RuntimeError("injected mid-case crash")
        return upload_part(session_id, part_number, options)

    subject.service._upload_part = explode_during_fault
    red(subject.run("s3_access_denied"), "injected mid-case crash")
    assert subject.world.bucket_policy == prior


def test_s3_storage_target_and_policy_guards_fail_closed():
    target = resolve_storage_target(_task_definition(prefix="tenant-a"), INSTALL_RESOURCES, STACK_ID)
    assert target == StorageTarget(STORAGE_BUCKET, TASK_ROLE, "tenant-a")

    policy = build_s3_deny_policy(target, None)
    validate_s3_deny_policy(policy, target)
    assert strip_s3_deny_policy(policy) is None

    with pytest.raises(InjectionGuardError):
        resolve_storage_target(_task_definition(bucket="foreign-standing-bucket"), INSTALL_RESOURCES, STACK_ID)
    with pytest.raises(InjectionGuardError):
        resolve_storage_target(_task_definition(bucket=""), INSTALL_RESOURCES, STACK_ID)
    with pytest.raises(InjectionGuardError):
        resolve_storage_target(
            _task_definition(role=f"arn:aws:iam::999999999999:role/{STACK_NAME}-task-role"),
            INSTALL_RESOURCES,
            STACK_ID,
        )
    with pytest.raises(InjectionGuardError):
        resolve_storage_target(_task_definition(), INSTALL_RESOURCES, STACK_ID.replace(STACK_NAME, "prod-stack"))

    wildcard = json.loads(json.dumps(policy))
    wildcard["Statement"][0]["Principal"] = "*"
    with pytest.raises(InjectionGuardError):
        validate_s3_deny_policy(wildcard, target)

    wrong_sid = json.loads(json.dumps(policy))
    wrong_sid["Statement"][0]["Sid"] = "OtherSid"
    with pytest.raises(InjectionGuardError):
        validate_s3_deny_policy(wrong_sid, target)
    assert policy["Statement"][0]["Sid"] == S3_DENY_STATEMENT_SID


def test_s3_ci_fixtures_pass_baseline_and_fail_closed_on_regressions():
    baseline = load_observations_file(FIXTURES / "all_cases_expected_baseline.json")
    assert "s3_access_denied" in baseline
    summary = evaluate_suite((get_case("s3_access_denied"),), {"s3_access_denied": baseline["s3_access_denied"]})
    assert summary.overall == "pass"

    for fixture_key, failed_assertion in (
        ("s3_detection_missed", "ops_inbox_entry"),
        ("s3_orphans_leaked", "no_storage_orphans"),
    ):
        obs = _fail_fixture(fixture_key)
        result = evaluate_case(get_case(obs.case_id), obs)
        assert result.status is OutcomeStatus.UNEXPECTED_FAIL
        by_name = {item.name: item for item in result.assertions}
        assert by_name[failed_assertion].executed is True
        assert by_name[failed_assertion].passed is False
