"""Unit tests for injection guards, data probe, and ops-inbox matching."""

from __future__ import annotations

from dataclasses import replace
import subprocess

import pytest

from launch_stack_aws import AwsCommandError, AwsJsonTransport
from tools.live_failure_suite import StackVariant, evaluate_suite, get_case, render_summary_markdown
from tools.live_failure_suite.assertions import (
    DataProbe,
    ProbeTransport,
    ops_inbox_kinds_between,
    redact_value,
)
from tools.live_failure_suite.cli import main as cli_main
from tools.live_failure_suite.models import CaseObservation
from tools.live_failure_suite.injectors import (
    InjectionGuardError,
    TargetContext,
    ChangeSetRequest,
    build_create_change_set_command,
    build_fis_start_command,
    resolve_fis_template,
    validate_bake_window_minutes,
    validate_case_variant,
    validate_fis_template_safety,
    validate_fis_template_scope,
    validate_stack_name,
    validate_stack_tags,
    verify_target_before_injection,
)


STACK_ID = "arn:aws:cloudformation:us-east-1:000000000000:stack/honua-gate-9/11111111-2222-3333-4444-555555555555"


def _fis_template(spec, stack_name, **overrides):
    target_tags = {"HonuaGate": "true", "honua:chaos-target": "true", "honua:stack-name": stack_name}
    if spec.required_stack_variant is not None:
        target_tags["honua:stack-variant"] = spec.required_stack_variant.value
    template = {
        "targets": {"target": {"resourceTags": target_tags, "selectionMode": "COUNT(1)"}},
        "actions": {"action": {"actionId": spec.injection.action_id, "parameters": {"forceFailover": "true"}}},
        "stopConditions": [{"source": "aws:cloudwatch:alarm", "value": "alarm"}],
    }
    return {"experimentTemplate": {**template, **overrides}}


def _ephemeral_stack_tags(stack_name: str, variant: str) -> list[dict[str, str]]:
    return [
        {"Key": "HonuaGate", "Value": "true"},
        {"Key": "honua:qualification", "Value": "true"},
        {"Key": "honua:chaos-target", "Value": "true"},
        {"Key": "honua:stack-name", "Value": stack_name},
        {"Key": "honua:stack-role", "Value": "ephemeral-test"},
        {"Key": "honua:lifecycle", "Value": "ephemeral"},
        {"Key": "honua:stack-variant", "Value": variant},
    ]


def test_stack_name_and_tag_guards_reject_non_gate_targets():
    validate_stack_name("honua-gate-123")
    with pytest.raises(InjectionGuardError):
        validate_stack_name("production-stack")
    with pytest.raises(InjectionGuardError):
        validate_stack_name("honua-gate-0")
    with pytest.raises(InjectionGuardError):
        validate_stack_name("honua-gate-ls-42")
    with pytest.raises(InjectionGuardError):
        validate_stack_tags({"Tags": [{"Key": "HonuaGate", "Value": "true"}]})
    validate_stack_tags({
        "Tags": [
            {"Key": "HonuaGate", "Value": "true"},
            {"Key": "honua:chaos-target", "Value": "true"},
        ]
    })


def test_bake_window_validation_enforces_bounds():
    validate_bake_window_minutes(5)
    validate_bake_window_minutes(30)
    with pytest.raises(InjectionGuardError):
        validate_bake_window_minutes(4)
    with pytest.raises(InjectionGuardError):
        validate_bake_window_minutes(31)
    with pytest.raises(InjectionGuardError):
        validate_bake_window_minutes(True)


def test_fis_template_scope_requires_tags_on_every_target():
    required = {"HonuaGate": "true", "honua:chaos-target": "true"}
    validate_fis_template_scope({"targets": {"tasks": {"resourceTags": required}}}, required)
    with pytest.raises(InjectionGuardError):
        validate_fis_template_scope({"targets": {"tasks": {"resourceTags": {"HonuaGate": "true"}}}}, required)
    with pytest.raises(InjectionGuardError):
        validate_fis_template_scope({"targets": {}}, required)


def test_resolve_fis_template_and_verify_target_use_injected_client():
    def fake_aws(*args):
        if args == ("fis", "list-experiment-templates"):
            return {
                "experimentTemplates": [
                    {
                        "id": "EXT1234567890",
                        "tags": {
                            "Name": "honua-gate-42-ecs-task-kill",
                            "HonuaGate": "true",
                            "honua:chaos-target": "true",
                            "honua:stack-name": "honua-gate-42",
                            "honua:stack-variant": "standard",
                            "honua:chaos-case": "ecs_task_kill",
                        },
                    }
                ]
            }
        if args == ("fis", "get-experiment-template", "--id", "EXT1234567890"):
            return _fis_template(get_case("ecs_task_kill"), "honua-gate-42")
        if args[:2] == ("cloudformation", "describe-stacks"):
            return {
                "Stacks": [{
                    "StackName": "honua-gate-42",
                    "Tags": _ephemeral_stack_tags("honua-gate-42", "standard"),
                    "Parameters": [{"ParameterKey": "StackVariant", "ParameterValue": "standard"}],
                }]
            }
        raise AssertionError(f"unexpected call: {args}")

    spec = get_case("ecs_task_kill")
    ctx = TargetContext(stack_name="honua-gate-42", region="us-east-1", client_token="tok-1")
    verify_target_before_injection(fake_aws, spec, ctx)
    template_id, _ = resolve_fis_template(fake_aws, spec, ctx)
    assert template_id == "EXT1234567890"
    assert build_fis_start_command(template_id, spec, ctx) == (
        "fis", "start-experiment",
        "--experiment-template-id", "EXT1234567890",
        "--client-token", "tok-1",
        "--tags",
        "HonuaGate=true,honua:chaos-target=true,honua:stack-name=honua-gate-42,"
        "honua:stack-variant=standard,honua:chaos-case=ecs_task_kill",
    )


def _make_ha_aws(tag_variant: str, param_variant: str):
    def fake_aws(*args):
        if args == ("fis", "list-experiment-templates"):
            return {
                "experimentTemplates": [{
                    "id": "EXHA12345678",
                    "tags": {
                        "Name": "honua-gate-42-database-failover",
                        "HonuaGate": "true",
                        "honua:chaos-target": "true",
                        "honua:stack-name": "honua-gate-42",
                        "honua:stack-variant": tag_variant,
                        "honua:chaos-case": "database_failover",
                    },
                }]
            }
        if args[:2] == ("fis", "get-experiment-template"):
            return _fis_template(get_case("database_failover"), "honua-gate-42")
        return {
            "Stacks": [{
                "StackName": "honua-gate-42",
                "Tags": _ephemeral_stack_tags("honua-gate-42", tag_variant),
                "Parameters": [{"ParameterKey": "StackVariant", "ParameterValue": param_variant}],
            }]
        }
    return fake_aws


def test_database_failover_fails_closed_on_non_ha_stack():
    spec = get_case("database_failover")
    with pytest.raises(InjectionGuardError):
        validate_case_variant(spec, StackVariant.STANDARD)
    standard_ctx = TargetContext(
        stack_name="honua-gate-42", region="us-east-1",
        stack_variant=StackVariant.STANDARD, client_token="tok-ha",
    )
    ha_ctx = TargetContext(
        stack_name="honua-gate-42", region="us-east-1",
        stack_variant=StackVariant.HIGH_AVAILABILITY, client_token="tok-ha",
    )
    with pytest.raises(InjectionGuardError):
        verify_target_before_injection(_make_ha_aws("high-availability", "high-availability"), spec, standard_ctx)
    with pytest.raises(InjectionGuardError):
        verify_target_before_injection(_make_ha_aws("standard", "high-availability"), spec, ha_ctx)
    with pytest.raises(InjectionGuardError):
        verify_target_before_injection(_make_ha_aws("high-availability", "standard"), spec, ha_ctx)


def test_database_failover_accepts_matching_ha_stack_and_template():
    spec = get_case("database_failover")
    ha_ctx = TargetContext(
        stack_name="honua-gate-42", region="us-east-1",
        stack_variant=StackVariant.HIGH_AVAILABILITY, client_token="tok-ha",
    )
    ha_aws = _make_ha_aws("high-availability", "high-availability")
    verify_target_before_injection(ha_aws, spec, ha_ctx)
    assert resolve_fis_template(ha_aws, spec, ha_ctx)[0] == "EXHA12345678"


def test_resolve_fis_template_rejects_other_stack_template():
    def fake_aws(*args):
        return {
            "experimentTemplates": [
                {
                    "id": "EXT9999999999",
                    "tags": {
                        "Name": "honua-gate-99-ecs-task-kill",
                        "HonuaGate": "true",
                        "honua:chaos-target": "true",
                        "honua:stack-name": "honua-gate-99",
                        "honua:chaos-case": "ecs_task_kill",
                    },
                }
            ]
        }

    spec = get_case("ecs_task_kill")
    ctx = TargetContext(stack_name="honua-gate-42", region="us-east-1", client_token="tok-1")
    with pytest.raises(InjectionGuardError):
        resolve_fis_template(fake_aws, spec, ctx)


def _resolve_among(templates):
    spec = get_case("ecs_task_kill")
    context = TargetContext(stack_name="honua-gate-42", region="us-east-1", client_token="tok-1")
    return resolve_fis_template(lambda *args: {"experimentTemplates": templates}, spec, context)


def test_missing_fis_template_error_names_the_searched_tags_and_what_differs():
    own = {"HonuaGate": "true", "honua:chaos-target": "true", "honua:stack-name": "honua-gate-42",
           "honua:stack-variant": "high-availability", "honua:chaos-case": "ecs_task_kill"}
    other = {**own, "honua:stack-name": "honua-gate-99"}
    with pytest.raises(InjectionGuardError) as refused:
        _resolve_among([{"id": "EXTown", "tags": own}, {"id": "EXTother", "tags": other}, {"id": "EXTbare"}])
    message = str(refused.value)
    assert "found 0 of 3 listed" in message
    for searched in ("HonuaGate=true", "honua:chaos-target=true", "honua:stack-name=honua-gate-42",
                     "honua:stack-variant=standard", "honua:chaos-case=ecs_task_kill"):
        assert searched in message
    assert "EXTown has honua:stack-variant=high-availability" in message
    assert "EXTother" not in message
    skipped = CaseObservation(case_id="ecs_task_kill", executed=False, error=message)
    summary = evaluate_suite([get_case("ecs_task_kill")], {"ecs_task_kill": skipped})
    assert message in render_summary_markdown(summary)


def test_empty_fis_listing_is_told_apart_from_a_tag_mismatch():
    with pytest.raises(InjectionGuardError, match="AWS listed no experiment template at all"):
        _resolve_among([])


def test_two_matching_fis_templates_are_refused():
    tags = {"HonuaGate": "true", "honua:chaos-target": "true", "honua:stack-name": "honua-gate-42",
            "honua:stack-variant": "standard", "honua:chaos-case": "ecs_task_kill"}
    with pytest.raises(InjectionGuardError, match="found 2 of 2 listed"):
        _resolve_among([{"id": "EXT1", "tags": tags}, {"id": "EXT2", "tags": tags}])


def test_denied_fis_listing_is_reported_as_denied():
    denied = subprocess.CompletedProcess(
        [], 254, "", "An error occurred (AccessDeniedException) when calling the ListExperimentTemplates operation")
    aws = AwsJsonTransport("us-east-1", runner=lambda *_args, **_options: denied)
    context = TargetContext(stack_name="honua-gate-42", region="us-east-1", client_token="tok-1")
    with pytest.raises(AwsCommandError, match=r"fis list-experiment-templates failed \(AccessDeniedException\)"):
        resolve_fis_template(aws, get_case("ecs_task_kill"), context)


@pytest.mark.parametrize("unsafe", [
    {"stopConditions": [{"source": "none"}]},
    {"stopConditions": []},
    {"actions": {"action": {"actionId": "aws:ecs:drain-container-instances"}}},
    {"targets": {"target": {"resourceTags": {"HonuaGate": "true", "honua:chaos-target": "true"}}}},
])
def test_unsafe_fis_template_is_refused_before_an_experiment_starts(unsafe):
    spec = get_case("ecs_task_kill")
    ctx = TargetContext(stack_name="honua-gate-42", region="us-east-1", client_token="tok-1")
    safe = _fis_template(spec, "honua-gate-42")["experimentTemplate"]
    validate_fis_template_safety(safe, spec, ctx)
    with pytest.raises(InjectionGuardError):
        validate_fis_template_safety({**safe, **unsafe}, spec, ctx)


def test_fis_template_must_stop_one_task_and_force_a_failover():
    context = TargetContext(
        stack_name="honua-gate-42", region="us-east-1", stack_variant=StackVariant.HIGH_AVAILABILITY)
    task_kill = get_case("ecs_task_kill")
    every_task = _fis_template(task_kill, "honua-gate-42")["experimentTemplate"]
    every_task["targets"]["target"]["selectionMode"] = "ALL"
    with pytest.raises(InjectionGuardError):
        validate_fis_template_safety(every_task, task_kill, context)

    failover = get_case("database_failover")
    plain_reboot = _fis_template(failover, "honua-gate-42")["experimentTemplate"]
    validate_fis_template_safety(plain_reboot, failover, context)
    plain_reboot["actions"]["action"]["parameters"] = {"forceFailover": "false"}
    with pytest.raises(InjectionGuardError):
        validate_fis_template_safety(plain_reboot, failover, context)


GOOD_IMAGE = "registry.example.invalid/honua@sha256:" + "a" * 64
BAD_IMAGE = "registry.example.invalid/honua@sha256:" + "b" * 64
CHANGE_SET_CONTEXT = TargetContext(
    stack_name="honua-gate-9",
    region="us-east-1",
    good_image_uri=GOOD_IMAGE,
    bad_image_uri=BAD_IMAGE,
    client_token="tok-2",
    existing_parameters=(
        {"ParameterKey": "StackVariant", "ParameterValue": "high-availability"},
        {"ParameterKey": "WatchdogMode", "ParameterValue": "Act"},
        {"ParameterKey": "ServerImageUri", "ParameterValue": GOOD_IMAGE},
    ),
    stack_id=STACK_ID,
)


def _change_set_command(case_id, context=CHANGE_SET_CONTEXT):
    return build_create_change_set_command(get_case(case_id), context, ChangeSetRequest("cs-test"))


def test_bad_image_change_set_rolls_back_and_keeps_other_parameters():
    command = _change_set_command("bad_image_deploy")
    assert "--on-stack-failure" in command and "ROLLBACK" in command
    assert "CAPABILITY_NAMED_IAM" in command and "CAPABILITY_AUTO_EXPAND" in command
    assert f"ParameterKey=ServerImageUri,ParameterValue={BAD_IMAGE}" in command
    assert "ParameterKey=StackVariant,UsePreviousValue=true" in command
    assert "ParameterKey=WatchdogMode,UsePreviousValue=true" in command
    assert "ParameterKey=ServerImageUri,UsePreviousValue=true" not in command


def test_config_change_sets_override_only_the_parameter_under_test():
    good_config = _change_set_command("upgrade_good_config")
    assert "ParameterKey=WatchdogMode,ParameterValue=NotifyOnly" in good_config
    assert "ParameterKey=WatchdogMode,UsePreviousValue=true" not in good_config
    assert (
        "ParameterKey=FeatureChangeWebhookSecretArn,ParameterValue="
        "arn:aws:secretsmanager:us-east-1:000000000000:secret:honua-gate-missing-webhook-AbC123"
    ) in _change_set_command("bad_config_push")
    assert (
        "ParameterKey=ApplicationDatabasePasswordGeneration,ParameterValue=rotate-tok-2"
    ) in _change_set_command("expired_credential")


@pytest.mark.parametrize(("case_id", "changes"), [
    ("bad_config_push", {"stack_id": STACK_ID.replace("gate-9/", "gate-8/")}),
    ("bad_image_deploy", {"existing_parameters": None}),
    ("bad_image_deploy", {"existing_parameters": ()}),
    ("upgrade_good_image", {"good_image_uri": "sha256:" + "a" * 64}),
    ("expired_credential", {"client_token": "UPPER_" + "x" * 30}),
])
def test_change_set_refuses_an_unsafe_context(case_id, changes):
    with pytest.raises(InjectionGuardError):
        _change_set_command(case_id, replace(CHANGE_SET_CONTEXT, **changes))


def _store_transport(store):
    return ProbeTransport(
        write_record=lambda key, value: store.__setitem__(key, dict(value)),
        read_record=store.get,
    )


def _written_probe(store):
    probe = DataProbe("probe-1", _store_transport(store))
    for second in (0, 20, 40):
        probe.write(f"2026-12-22T00:00:{second:02d}Z")
    return probe


def test_data_probe_matches_when_every_acknowledged_write_survives():
    store = {}
    probe = _written_probe(store)
    result = probe.verify("2026-12-22T00:01:00Z")
    assert result.matched is True
    assert (result.written_at, result.last_acknowledged_at) == ("2026-12-22T00:00:00Z", "2026-12-22T00:00:40Z")
    assert len(store) == 3


@pytest.mark.parametrize("damage", [
    lambda store: store.pop("probe-1-3"),
    lambda store: store["probe-1-2"].update(writtenAt="altered"),
])
def test_data_probe_detects_one_lost_or_altered_write(damage):
    store = {}
    probe = _written_probe(store)
    damage(store)
    assert probe.verify("2026-12-22T00:01:00Z").matched is False


def test_data_probe_without_an_acknowledged_write_cannot_be_verified():
    with pytest.raises(ValueError):
        DataProbe("probe-1", _store_transport({})).verify("2026-12-22T00:01:00Z")


def test_ops_inbox_kinds_ignore_findings_from_outside_the_case():
    findings = [
        {"rule": "rds-failover", "detectedAt": "2026-12-21T23:59:59Z"},
        {"rule": "cloudwatch-alarm", "detectedAt": "2026-12-22T00:00:30Z"},
        {"rule": "ecs-deployment-failed", "detectedAt": "2026-12-22T00:05:01Z"},
    ]
    window = ("2026-12-22T00:00:00Z", "2026-12-22T00:05:00Z")
    assert ops_inbox_kinds_between(findings, window) == ("cloudwatch-alarm",)
    with pytest.raises(ValueError):
        ops_inbox_kinds_between([{"rule": "rds-failover"}], window)


def test_redaction_removes_arns_and_account_ids():
    sanitized = redact_value("arn:aws:sqs:us-east-1:000000000000:example-queue 000000000000")
    assert "000000000000" not in sanitized
    assert "arn:aws:" not in sanitized


def test_cli_run_refuses_without_execute_flag(tmp_path):
    assert cli_main([
        "run", "--stack-name", "honua-gate-7", "--case-set", "core", "--run-token", "tok-1",
        "--out", str(tmp_path),
    ]) == 1
