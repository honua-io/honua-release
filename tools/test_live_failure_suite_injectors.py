"""Unit tests for injection guards, data probe, and ops-inbox matching."""

from __future__ import annotations

import pytest

from tools.live_failure_suite import StackVariant, get_case
from tools.live_failure_suite.assertions import (
    ProbeTransport,
    create_data_probe,
    match_ops_inbox_entries,
    redact_value,
    verify_data_probe,
)
from tools.live_failure_suite.cli import main as cli_main
from tools.live_failure_suite.injectors import (
    InjectionGuardError,
    TargetContext,
    build_create_change_set_command,
    build_fis_start_command,
    resolve_fis_template_id,
    validate_bake_window_minutes,
    validate_case_variant,
    validate_fis_template_scope,
    validate_stack_name,
    validate_stack_tags,
    verify_target_before_injection,
)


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
                            "honua:stack-role": "fis-template",
                            "honua:stack-variant": "standard",
                            "honua:chaos-case": "ecs_task_kill",
                        },
                    }
                ]
            }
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
    template_id = resolve_fis_template_id(fake_aws, spec, ctx)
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
                        "honua:stack-role": "fis-template",
                        "honua:stack-variant": tag_variant,
                        "honua:chaos-case": "database_failover",
                    },
                }]
            }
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
    assert resolve_fis_template_id(ha_aws, spec, ha_ctx) == "EXHA12345678"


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
                        "honua:stack-role": "fis-template",
                        "honua:chaos-case": "ecs_task_kill",
                    },
                }
            ]
        }

    spec = get_case("ecs_task_kill")
    ctx = TargetContext(stack_name="honua-gate-42", region="us-east-1", client_token="tok-1")
    with pytest.raises(InjectionGuardError):
        resolve_fis_template_id(fake_aws, spec, ctx)


def test_change_set_command_uses_rollback_and_validates_image_uri_and_config():
    good_uri = "registry.example.invalid/honua@sha256:" + "a" * 64
    bad_uri = "registry.example.invalid/honua@sha256:" + "b" * 64
    existing = (
        {"ParameterKey": "StackVariant", "ParameterValue": "high-availability"},
        {"ParameterKey": "WatchdogMode", "ParameterValue": "Act"},
        {"ParameterKey": "ServerImageUri", "ParameterValue": good_uri},
    )
    ctx = TargetContext(
        stack_name="honua-gate-9",
        region="us-east-1",
        good_image_uri=good_uri,
        bad_image_uri=bad_uri,
        client_token="tok-2",
        existing_parameters=existing,
    )
    img_cmd = build_create_change_set_command(get_case("bad_image_deploy"), ctx, "cs-bad-img")
    assert "--on-stack-failure" in img_cmd and "ROLLBACK" in img_cmd
    assert f"ParameterKey=ServerImageUri,ParameterValue={bad_uri}" in img_cmd
    assert "ParameterKey=StackVariant,UsePreviousValue=true" in img_cmd
    assert "ParameterKey=WatchdogMode,UsePreviousValue=true" in img_cmd
    assert "ParameterKey=ServerImageUri,UsePreviousValue=true" not in img_cmd
    good_cfg_cmd = build_create_change_set_command(get_case("upgrade_good_config"), ctx, "cs-good-cfg")
    assert "ParameterKey=WatchdogMode,ParameterValue=NotifyOnly" in good_cfg_cmd
    assert "ParameterKey=WatchdogMode,UsePreviousValue=true" not in good_cfg_cmd
    bad_cfg_cmd = build_create_change_set_command(get_case("bad_config_push"), ctx, "cs-bad-cfg")
    assert "ParameterKey=OidcAuthority,ParameterValue=https://invalid.example.invalid/oidc" in bad_cfg_cmd
    cred_cmd = build_create_change_set_command(get_case("expired_credential"), ctx, "cs-cred")
    assert "ParameterKey=ApplicationDatabasePasswordGeneration,ParameterValue=rotate-tok-2" in cred_cmd
    with pytest.raises(InjectionGuardError):
        build_create_change_set_command(
            get_case("bad_image_deploy"),
            TargetContext(stack_name="honua-gate-9", region="us-east-1", bad_image_uri=bad_uri),
            "cs-missing-params",
        )
    with pytest.raises(InjectionGuardError):
        build_create_change_set_command(
            get_case("upgrade_good_image"),
            TargetContext(
                stack_name="honua-gate-9", region="us-east-1",
                good_image_uri="sha256:" + "a" * 64, existing_parameters=existing,
            ),
            "cs-bad",
        )
    with pytest.raises(InjectionGuardError):
        build_create_change_set_command(
            get_case("expired_credential"),
            TargetContext(
                stack_name="honua-gate-9", region="us-east-1",
                client_token="UPPER_" + "x" * 30, existing_parameters=existing,
            ),
            "cs-bad-gen",
        )


def test_write_then_verify_probe_retains_record_until_post_recovery_verify():
    store = {}
    deleted = []
    ok_transport = ProbeTransport(
        write_record=lambda k, v: store.__setitem__(k, dict(v)),
        read_record=lambda k: store.get(k),
        delete_record=lambda k: deleted.append(k),
    )
    pending = create_data_probe("probe-1", ok_transport, "t1")
    assert "probe-1" in store
    assert deleted == []
    matched = verify_data_probe(pending, ok_transport, "t2")
    assert matched.matched is True
    assert deleted == ["probe-1"]

    lost_transport = ProbeTransport(
        write_record=lambda k, v: None,
        read_record=lambda k: None,
        delete_record=lambda k: None,
    )
    pending_lost = create_data_probe("probe-2", lost_transport, "t1")
    lost = verify_data_probe(pending_lost, lost_transport, "t2")
    assert lost.matched is False


def test_ops_inbox_matching_and_redaction():
    found = match_ops_inbox_entries(
        "task_recovered",
        [{"stage": "task_recovered"}],
        [{"kind": "database_recovered"}],
    )
    assert found == ("task_recovered", "database_recovered")
    sanitized = redact_value("arn:aws:sqs:us-east-1:000000000000:example-queue 000000000000")
    assert "000000000000" not in sanitized
    assert "arn:aws:" not in sanitized


def test_cli_run_refuses_without_execute_flag(tmp_path):
    assert cli_main([
        "run", "--stack-name", "honua-gate-7", "--case-set", "core", "--out", str(tmp_path),
    ]) == 1
