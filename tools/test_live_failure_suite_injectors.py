"""Unit tests for injection guards, data probe, and ops-inbox matching."""

from __future__ import annotations

import pytest

from tools.live_failure_suite import get_case
from tools.live_failure_suite.assertions import (
    ProbeTransport,
    match_ops_inbox_entries,
    redact_value,
    run_data_probe,
)
from tools.live_failure_suite.cli import main as cli_main
from tools.live_failure_suite.injectors import (
    InjectionGuardError,
    TargetContext,
    build_create_change_set_command,
    build_fis_start_command,
    resolve_fis_template_id,
    validate_fis_template_scope,
    validate_stack_name,
    validate_stack_tags,
    verify_target_before_injection,
)


def test_stack_name_and_tag_guards_reject_non_gate_targets():
    validate_stack_name("honua-gate-123")
    with pytest.raises(InjectionGuardError):
        validate_stack_name("production-stack")
    with pytest.raises(InjectionGuardError):
        validate_stack_tags({"Tags": [{"Key": "HonuaGate", "Value": "true"}]})
    validate_stack_tags({
        "Tags": [
            {"Key": "HonuaGate", "Value": "true"},
            {"Key": "honua:chaos-target", "Value": "true"},
        ]
    })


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
                            "honua:chaos-case": "ecs_task_kill",
                        },
                    }
                ]
            }
        if args[:2] == ("cloudformation", "describe-stacks"):
            return {
                "Stacks": [{
                    "StackName": "honua-gate-42",
                    "Tags": [
                        {"Key": "HonuaGate", "Value": "true"},
                        {"Key": "honua:chaos-target", "Value": "true"},
                        {"Key": "honua:stack-name", "Value": "honua-gate-42"},
                        {"Key": "honua:stack-role", "Value": "warm-test"},
                    ],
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
        "--tags", "HonuaGate=true,honua:chaos-target=true,honua:stack-name=honua-gate-42,honua:chaos-case=ecs_task_kill",
    )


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


def test_change_set_command_uses_rollback_and_validates_digest():
    good_digest = "sha256:" + "a" * 64
    bad_digest = "sha256:" + "b" * 64
    ctx = TargetContext(
        stack_name="honua-gate-9",
        region="us-east-1",
        good_image_digest=good_digest,
        bad_image_digest=bad_digest,
        client_token="tok-2",
    )
    cmd = build_create_change_set_command(get_case("bad_image_deploy"), ctx, "cs-bad-img")
    assert "--on-stack-failure" in cmd and "ROLLBACK" in cmd
    assert f"ParameterKey=ServerImageDigest,ParameterValue={bad_digest}" in cmd
    with pytest.raises(InjectionGuardError):
        build_create_change_set_command(
            get_case("upgrade_good_image"),
            TargetContext(stack_name="honua-gate-9", region="us-east-1", good_image_digest="not-a-digest"),
            "cs-bad",
        )


def test_write_then_verify_probe_detects_match_and_loss():
    store = {}
    deleted = []
    ok_transport = ProbeTransport(
        write_record=lambda k, v: store.__setitem__(k, dict(v)),
        read_record=lambda k: store.get(k),
        delete_record=lambda k: deleted.append(k),
    )
    matched = run_data_probe("probe-1", ok_transport, ("t1", "t2"))
    assert matched.matched is True
    assert deleted == ["probe-1"]

    lost_transport = ProbeTransport(
        write_record=lambda k, v: None,
        read_record=lambda k: None,
        delete_record=lambda k: None,
    )
    lost = run_data_probe("probe-2", lost_transport, ("t1", "t2"))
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
