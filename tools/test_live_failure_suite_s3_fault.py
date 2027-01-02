"""Regression tests for the S3 access-denial live failure case, guards, and fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.live_failure_fake_service import Answer
from tools.live_failure_fakes import ACCOUNT, INSTALL_RESOURCES, STACK_ID, STACK_NAME, STORAGE_BUCKET, TASK_ROLE_ARN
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
from tools.live_failure_suite.aws_calls import AwsCommandError
from tools.live_failure_suite.injectors import (
    DEFAULT_STORAGE_KEY_PREFIX,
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


def _fail_fixture(name: str):
    data = json.loads((FIXTURES / "fail_closed_cases.json").read_text(encoding="utf-8"))
    return observation_from_dict(data[name])


def test_s3_access_denied_is_registered_in_storage_set_and_release_gates():
    spec = get_case("s3_access_denied")
    assert spec.kind is CaseKind.FAILURE
    assert spec.pass_rule.expected_ops_inbox_kind == "object-storage-unreachable"
    assert set(spec.pass_rule.extra_assertions) == {
        "storage_error_retryable",
        "retry_upload_succeeded",
        "no_storage_orphans",
    }
    assert CASE_SETS["storage"] == ("s3_access_denied",)
    assert "s3_access_denied" in CASE_SETS["all"]
    assert "s3_access_denied" not in CASE_SETS["core"]
    assert "s3_access_denied" not in CASE_SETS["failure"]
    plan = json.loads((ROOT / "certification" / "release-gates.v1.json").read_text(encoding="utf-8"))
    runs_itself = next(item for item in plan["gates"] if item["id"] == "runs-itself")
    assert [case["producer"] for case in runs_itself["cases"] if case["id"] == "s3_access_denied"] == ["live-failure-suite"]


@pytest.mark.parametrize("variant", [STANDARD, HA])
def test_s3_access_denied_passes_with_prefixed_keys_and_no_task_definition_call(variant):
    subject = lab(variant)
    summary = subject.run("s3_access_denied")
    assert summary.overall == "pass", [(item.case_id, item.error) for item in summary.results]
    assert summary.results[0].status is OutcomeStatus.PASS
    assert subject.aws.did("ecs", "describe-task-definition") == 0
    with pytest.raises(AssertionError, match="describe-task-definition"):
        subject.aws("ecs", "describe-task-definition", "--task-definition", "server:1")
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
    assert subject.world.s3_objects
    assert all(key.startswith(f"{DEFAULT_STORAGE_KEY_PREFIX}/staged-uploads/") for key in subject.world.s3_objects)
    assert not any("part-" in key for key in subject.world.s3_objects)
    aborted = [sid.replace("-", "") for sid, info in subject.service.uploads.sessions.items() if info["state"] == "Aborted"]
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
    Answer(503, {"detail": "Storage unavailable"}, {"Retry-After": "5"}),
    Answer(503, None, {"Retry-After": "5"}),
    Answer(503, {"code": "upload.other_error", "detail": "Storage unavailable"}, {"Retry-After": "5"}),
    Answer(503, {"code": "upload.storage_unavailable", "detail": f"denied on {STORAGE_BUCKET}"}, {"Retry-After": "5"}),
    Answer(503, {"code": "upload.storage_unavailable", "detail": f"account {ACCOUNT}"}, {"Retry-After": "5"}),
])
def test_s3_access_denied_fails_when_error_is_not_retryable_missing_code_or_leaks(bad_answer):
    subject = lab()
    subject.service.uploads.outage_answer = bad_answer
    red(subject.run("s3_access_denied"), "storage_error_retryable")
    assert subject.world.bucket_policy is None


def test_s3_access_denied_fails_when_retry_upload_never_recovers():
    subject = lab()
    subject.service.uploads.retry_always_fails = True
    red(subject.run("s3_access_denied"), "timed out waiting for the install to recover")
    assert subject.world.bucket_policy is None


@pytest.mark.parametrize("leak_mode", ["object", "multipart"])
def test_s3_access_denied_fails_when_orphans_remain_after_cleanup(leak_mode):
    subject = lab()
    if leak_mode == "object":
        subject.service.uploads.leak_orphan_object = True
    else:
        subject.service.uploads.leak_multipart_upload = True
    red(subject.run("s3_access_denied"), "no_storage_orphans")
    assert subject.world.bucket_policy is None


def test_s3_access_denied_fails_closed_when_staged_part_is_not_visible_under_prefix():
    subject = lab()
    subject.service.uploads.key_prefix = "other-prefix"
    red(subject.run("s3_access_denied"), "staged upload part was not visible under prefix")
    assert subject.world.bucket_policy is None


@pytest.mark.parametrize("prior", [
    None,
    {
        "Version": "2012-10-17",
        "Statement": [{"Sid": "ExistingRule", "Effect": "Deny", "Principal": "*", "Action": "s3:*", "Resource": "*"}],
    },
])
def test_s3_access_denied_restores_policy_when_put_applies_then_times_out(prior):
    subject = lab()
    subject.world.bucket_policy = json.loads(json.dumps(prior)) if prior else None
    real_put = subject.aws.s3api_put_bucket_policy
    applied_once = False

    def apply_then_timeout(*command):
        nonlocal applied_once
        args = list(command[2:])
        options = dict(zip(args[::2], args[1::2]))
        real_put(options, args)
        if not applied_once:
            applied_once = True
            raise TimeoutError("aws s3api put-bucket-policy timed out after applying policy")
        return {}

    subject.aws.overrides["s3api", "put-bucket-policy"] = apply_then_timeout
    red(subject.run("s3_access_denied"), "timed out after applying policy")
    assert subject.world.bucket_policy == prior


def test_s3_access_denied_restores_bucket_policy_even_on_mid_case_error():
    prior = {
        "Version": "2012-10-17",
        "Statement": [{"Sid": "ExistingRule", "Effect": "Deny", "Principal": "*", "Action": "s3:*", "Resource": "*"}],
    }
    subject = lab()
    subject.world.bucket_policy = json.loads(json.dumps(prior))
    upload_part = subject.service.uploads.upload_part

    def explode_during_fault(session_id, part_number, options):
        if subject.world.s3_denied:
            raise RuntimeError("injected mid-case crash")
        return upload_part(session_id, part_number, options)

    subject.service.uploads.upload_part = explode_during_fault
    red(subject.run("s3_access_denied"), "injected mid-case crash")
    assert subject.world.bucket_policy == prior


def test_s3_access_denied_polls_through_policy_propagation_delay_and_cleans_pre_deny_sessions():
    subject = lab()
    subject.service.uploads.deny_delay_attempts = 2
    summary = subject.run("s3_access_denied")
    assert summary.overall == "pass", [(item.case_id, item.error) for item in summary.results]
    aborted = [sid for sid, info in subject.service.uploads.sessions.items() if info["state"] == "Aborted"]
    assert len(aborted) == 3
    assert not any("part-" in key for key in subject.world.s3_objects)


def test_s3_access_denied_replays_complete_after_lost_answer_and_completion_in_progress():
    subject = lab()
    subject.service.uploads.complete_in_progress_responses = 2
    subject.service.uploads.lose_complete_responses = 1
    summary = subject.run("s3_access_denied")
    assert summary.overall == "pass", [(item.case_id, item.error) for item in summary.results]


def test_s3_access_denied_exempts_injected_s3_refusals_but_catches_other_refusals():
    subject = lab()
    upload_part = subject.service.uploads.upload_part

    def log_s3_refusals_during_fault(session_id, part_number, options):
        if subject.world.s3_denied:
            for _ in range(3):
                subject.world.write_log(
                    **{"@l": "Warning", "@mt": "User is not authorized to perform: s3:PutObject on resource"}
                )
        return upload_part(session_id, part_number, options)

    subject.service.uploads.upload_part = log_s3_refusals_during_fault
    assert subject.run("s3_access_denied").overall == "pass"

    unrelated = lab()
    unrelated_upload = unrelated.service.uploads.upload_part

    def log_unrelated_refusals(session_id, part_number, options):
        if unrelated.world.s3_denied:
            for _ in range(2):
                unrelated.world.write_log(
                    **{"@l": "Warning", "@mt": "User is not authorized to perform: secretsmanager:PutSecretValue"}
                )
        return unrelated_upload(session_id, part_number, options)

    unrelated.service.uploads.upload_part = log_unrelated_refusals
    red(unrelated.run("s3_access_denied"), "AWS refused the server secretsmanager:PutSecretValue 2 times")

    post_recovery = lab()
    complete_upload = post_recovery.service.uploads.complete

    def log_post_recovery_s3_refusals(session_id):
        result = complete_upload(session_id)
        for _ in range(2):
            post_recovery.world.write_log(
                **{"@l": "Warning", "@mt": "User is not authorized to perform: s3:PutObject on resource"}
            )
        return result

    post_recovery.service.uploads.complete = log_post_recovery_s3_refusals
    red(post_recovery.run("s3_access_denied"), "AWS refused the server s3:PutObject 2 times")


def test_s3_storage_target_and_policy_guards_fail_closed():
    target = resolve_storage_target(INSTALL_RESOURCES, STACK_ID)
    assert target == StorageTarget(STORAGE_BUCKET, TASK_ROLE_ARN, DEFAULT_STORAGE_KEY_PREFIX)

    policy = build_s3_deny_policy(target, None)
    validate_s3_deny_policy(policy, target)
    assert strip_s3_deny_policy(policy) is None

    with pytest.raises(InjectionGuardError):
        resolve_storage_target({**INSTALL_RESOURCES, "FilesBucket": ""}, STACK_ID)
    with pytest.raises(InjectionGuardError):
        resolve_storage_target({**INSTALL_RESOURCES, "FilesBucket": "INVALID_BUCKET"}, STACK_ID)
    with pytest.raises(InjectionGuardError):
        resolve_storage_target({**INSTALL_RESOURCES, "TaskRole": ""}, STACK_ID)
    with pytest.raises(InjectionGuardError):
        resolve_storage_target({**INSTALL_RESOURCES, "TaskRole": "bad/path/role"}, STACK_ID)
    with pytest.raises(InjectionGuardError):
        resolve_storage_target(INSTALL_RESOURCES, STACK_ID.replace(STACK_NAME, "prod-stack"))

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


def test_a_refused_policy_starts_no_fault():
    subject = lab()

    def refuse(*_arguments):
        raise AwsCommandError("refused (AccessDenied)", "AccessDenied")

    subject.aws.overrides["s3api", "put-bucket-policy"] = refuse
    summary = subject.run("s3_access_denied")
    red(summary, "refused (AccessDenied)")
    assert "no recovery was measured" not in str(summary.results[0])
    assert subject.world.bucket_policy is None
