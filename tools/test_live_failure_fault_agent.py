"""Only the gate's own copy of the template carries the agent that can kill the server, and nothing else in it changes."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import signal
import subprocess
from types import SimpleNamespace

import pytest

from gate_lane_role_fake import as_gate_lane
import live_failure_stack
from live_failure_suite import fault_agent
from live_failure_suite.cases import CASES
from live_failure_suite.injectors import InjectionGuardError, validate_case_variant
from live_failure_suite.models import StackVariant
from runs_itself_install import InstallConfig
from tools.live_failure_fakes import RUN_ID, STACK_ID, STACK_NAME

ROLE_ARN = "arn:aws:iam::000000000000:role/HonuaGateCfn"
SHARED = {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:policy/HonuaGateWorkloadBoundary"}
OWN_SECRET = "arn:aws:secretsmanager:us-east-1:000000000000:secret:honua-gate/idp/hard-kill-AbC123"
SIGN_IN = {"HONUA_GATE_OIDC_AUTHORITY": "https://id.example", "HONUA_GATE_OIDC_CLIENT_ID": "client",
           "HONUA_GATE_OIDC_CLIENT_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:000000000000:secret:honua-gate/idp/client-secret-AbC123",
           "HONUA_GATE_HARD_KILL_OIDC_CLIENT_ID": "hard-kill-client", "HONUA_GATE_HARD_KILL_OIDC_CLIENT_SECRET_ARN": OWN_SECRET}
TASK_ARN = "arn:aws:ecs:us-east-1:000000000000:task/honua-gate-42-Cluster-a/b1"


def gate_template():
    log = {"LogDriver": "awslogs", "Options": {"awslogs-group": {"Ref": "ApplicationLogs"}, "awslogs-stream-prefix": "server"}}
    role = {"Type": "AWS::IAM::Role", "Properties": {"PermissionsBoundary": SHARED, "Policies": [
        {"PolicyName": "runtime", "PolicyDocument": {"Statement": [
            {"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": "*"}]}}]}}
    return {"Resources": {
        "ServerTask": {"Type": "AWS::ECS::TaskDefinition", "Properties": {"ContainerDefinitions": [
            {"Name": "volume-init", "Image": "client"},
            {"Name": "honua", "Image": "server", "Essential": True, "LogConfiguration": log, "Secrets": [
                {"Name": "HONUA_ADMIN_PASSWORD", "ValueFrom": {"Ref": "AdminSecret"}},
                {"Fn::If": ["Webhook", {"Name": "WEBHOOK", "ValueFrom": "x"}, {"Ref": "AWS::NoValue"}]}]}]}},
        "TaskRole": role, "WatchdogRole": copy.deepcopy(role),
        "Endpoint": {"Type": "AWS::EC2::VPCEndpoint", "Properties": {"PolicyDocument": {"Statement": [
            {"Effect": "Allow", "Action": "*", "Resource": "*"}]}}}}}


@pytest.fixture
def changed():
    return fault_agent.add_fault_agent(gate_template(), STACK_NAME)


def test_only_the_task_and_the_boundaries_change(changed):
    original = gate_template()
    task, before = (item["Resources"].pop("ServerTask")["Properties"] for item in (changed, original))
    agent = task["ContainerDefinitions"].pop()
    assert (task.pop("PidMode"), task.pop("EnableFaultInjection")) == ("task", True)
    assert task == before
    assert agent["Name"] == "fault-agent" and agent["Essential"] is False and agent["User"] == "0:0"
    assert agent["LogConfiguration"]["Options"]["awslogs-stream-prefix"] == "fault-agent"
    added = changed["Resources"]["TaskRole"]["Properties"]["Policies"].pop()
    for name in ("TaskRole", "WatchdogRole"):
        boundary = changed["Resources"][name]["Properties"].pop("PermissionsBoundary")
        assert boundary == {"Fn::Sub": SHARED["Fn::Sub"].replace("GateWorkload", "GateFaultWorkload")}
        del original["Resources"][name]["Properties"]["PermissionsBoundary"]
    assert changed == original
    pass_role, activate = added["PolicyDocument"]["Statement"]
    assert pass_role["Resource"] == {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/HonuaGateFaultAgent"}
    assert pass_role["Condition"] == {"StringEquals": {"iam:PassedToService": "ssm.amazonaws.com"}}
    assert activate["Action"] == ["ssm:CreateActivation", "ssm:AddTagsToResource"]
    assert activate["Condition"] == {"StringEquals": {
        "aws:RequestTag/HonuaGate": "true", "aws:RequestTag/honua:stack-name": STACK_NAME}}


def test_the_agent_image_is_pinned_and_recorded():
    record = fault_agent.evidence(gate_template())
    assert record["image"].startswith("public.ecr.aws/amazon-ssm-agent/amazon-ssm-agent@sha256:")
    assert len(record["image"].rpartition(":")[2]) == 64 and record["pulledFrom"] == "public.ecr.aws"
    assert len(record["differencesFromCustomer"]) == 6
    assert record["serverSecrets"] == ["HONUA_ADMIN_PASSWORD"]
    assert record["secretFromOutsideTheStack"] == "the hard-kill sign-in client secret"


def test_the_customer_template_reads_clean_and_the_changed_copy_does_not(changed):
    assert fault_agent.kill_access(gate_template()) == []
    assert fault_agent.kill_access(changed) == [
        "ServerTask: PidMode", "ServerTask: EnableFaultInjection", "ServerTask: an agent container",
        "TaskRole: the right ssm:CreateActivation"]
    with pytest.raises(fault_agent.FaultAgentError, match="already has ServerTask: PidMode"):
        fault_agent.add_fault_agent(changed, STACK_NAME)


@pytest.mark.parametrize("statement, given", [
    ({"Effect": "Allow", "Action": "ssm:*"}, True),
    ({"Effect": "Allow", "Action": ["s3:GetObject", "ssm:createactivation"]}, True),
    ({"Effect": "Allow", "NotAction": ["iam:*"]}, True),
    ({"Effect": "Allow", "NotAction": ["ssm:*"]}, False),
    ({"Effect": "Deny", "Action": "*"}, False),
    ({"Effect": "Allow", "Action": "ssm:GetParameter"}, False)])
def test_every_form_of_the_right_to_activate_is_found(statement, given):
    template = gate_template()
    policies = template["Resources"]["TaskRole"]["Properties"]["Policies"]
    policies.append({"Fn::If": ["Something", {"PolicyDocument": {"Statement": [statement]}}, {"Ref": "AWS::NoValue"}]})
    assert bool(fault_agent.kill_access(template)) is given


def test_a_role_without_the_shared_boundary_is_refused():
    template = gate_template()
    del template["Resources"]["WatchdogRole"]["Properties"]["PermissionsBoundary"]
    with pytest.raises(fault_agent.FaultAgentError, match="role WatchdogRole"):
        fault_agent.add_fault_agent(template, STACK_NAME)


@pytest.mark.parametrize("parameters, problem", [
    ({"OidcClientSecretArn": SIGN_IN["HONUA_GATE_OIDC_CLIENT_SECRET_ARN"]}, "OidcClientSecretArn"),
    ({"OidcClientSecretArn": OWN_SECRET + "-other"}, "OidcClientSecretArn"),
    ({"FeatureChangeWebhookSecretArn": OWN_SECRET}, "FeatureChangeWebhookSecretArn"),
    ({"FeatureChangeWebhookSecretArn": "arn:x"}, "FeatureChangeWebhookSecretArn"),
    ({"OptionalFeatures": "public-data,batch"}, "feature batch")])
def test_an_outside_secret_or_the_batch_feature_is_refused(parameters, problem):
    with pytest.raises(fault_agent.FaultAgentError, match=problem):
        fault_agent.refuse_outside_secrets(parameters)
    fault_agent.refuse_outside_secrets({"OidcClientSecretArn": "", "OptionalFeatures": "public-data"})


@pytest.fixture
def config(tmp_path):
    return InstallConfig(
        run_id=RUN_ID, attempt="1", image="ghcr.io/honua-io/honua-server@sha256:" + "0" * 64, cfn_role_arn=ROLE_ARN,
        admin_email="ops@example.invalid", harness_dir=tmp_path / "harness", journal_dir=tmp_path / "journal")


def test_the_install_request_of_each_variant(config):
    hard, standard = (live_failure_stack.install_request(config, variant, SIGN_IN)
                      for variant in (StackVariant.HARD_KILL, StackVariant.STANDARD))
    assert hard.parameters["TemplateUrl"].endswith("/hard-kill.yaml")
    assert standard.parameters["TemplateUrl"].endswith("/deploy.yaml")
    assert (hard.parameters["OidcClientId"], hard.parameters["OidcClientSecretArn"]) == ("hard-kill-client", OWN_SECRET)
    assert hard.parameters["StackVariant"] == hard.tags["honua:stack-variant"] == "standard"
    assert hard.tags["honua:gate-variant"] == "hard-kill" and "honua:gate-variant" not in standard.tags


@pytest.mark.parametrize("variant", [item for item in StackVariant if item is not StackVariant.HARD_KILL])
def test_no_other_install_gets_the_hard_kill_client(config, variant):
    given = live_failure_stack.install_request(config, variant, SIGN_IN).parameters
    assert given["OidcClientSecretArn"] == SIGN_IN["HONUA_GATE_OIDC_CLIENT_SECRET_ARN"]
    assert "hard-kill" not in json.dumps(given)


@pytest.mark.parametrize("variable", sorted(live_failure_stack.HARD_KILL_OIDC_PARAMETERS.values()))
def test_the_hard_kill_install_never_starts_without_its_own_sign_in(config, variable):
    with pytest.raises(ValueError, match=variable):
        live_failure_stack.install_request(config, StackVariant.HARD_KILL, {**SIGN_IN, variable: ""})


@pytest.mark.parametrize("variant", [StackVariant.HARD_KILL, StackVariant.STANDARD])
def test_only_the_hard_kill_install_is_made_from_the_changed_copy(config, monkeypatch, variant):
    uploaded = {}

    def answer(_service, operation, *args):
        if operation == "get-object":
            Path(args[-1]).write_text(json.dumps(gate_template()), encoding="utf-8")
        if operation == "put-object":
            options = dict(zip(args[::2], args[1::2]))
            body = Path(options["--body"])
            uploaded[options["--key"].rpartition("/")[2]] = json.loads(body.read_text()) if body.is_file() else None
        return {"StackId": STACK_ID, "Stacks": [{}]}

    for step in ("validate_config", "build_disposable_template", "publish_bound_template"):
        monkeypatch.setattr(live_failure_stack, step, lambda *_: None)
    monkeypatch.setattr(live_failure_stack, "discover_installation", lambda *_: SimpleNamespace(origin="https://x"))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    for name, value in SIGN_IN.items():
        monkeypatch.setenv(name, value)
    live_failure_stack.create_install(config, as_gate_lane(answer), variant)
    recorded = json.loads((config.journal_dir / "stacks.json").read_text())["install"]
    if variant is StackVariant.STANDARD:
        assert set(uploaded) == {"ephemeral-test-stack.yaml"} and "faultAgent" not in recorded
    else:
        assert uploaded["hard-kill.yaml"] == fault_agent.add_fault_agent(gate_template(), STACK_NAME)
        assert recorded["faultAgent"] == fault_agent.evidence(gate_template())


@pytest.mark.parametrize("case", sorted(CASES))
def test_no_other_case_may_run_on_the_hard_kill_install(case):
    if CASES[case].required_stack_variant is not StackVariant.HARD_KILL:
        with pytest.raises(InjectionGuardError):
            validate_case_variant(CASES[case], StackVariant.HARD_KILL)


STUBS = {
    "dnf": "exit 0",
    "curl": f"echo '{{\"TaskARN\": \"{TASK_ARN}\"}}'",
    "aws": 'echo "$AWS_DEFAULT_REGION $*" >> "$CALLS"\n[[ "$2" != create-activation ]] || '
           "echo '{\"ActivationId\": \"act-1\", \"ActivationCode\": \"code-1\"}'",
    "amazon-ssm-agent": 'echo "agent $*" >> "$CALLS"\n[[ $# -gt 0 ]] || { touch "$READY"; exec sleep 60; }',
}


def test_the_agent_script_registers_once_with_every_tag_and_removes_itself(tmp_path):
    for name, body in STUBS.items():
        (tmp_path / name).write_text(f"#!/bin/bash\n{body}\n")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "registration").write_text('{"ManagedInstanceID": "mi-1"}')
    script = fault_agent.AGENT_SCRIPT.read_text().replace("/var/lib/amazon/ssm/registration", str(tmp_path / "registration"))
    calls, ready = tmp_path / "calls", tmp_path / "ready"
    process = subprocess.Popen(["/bin/bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={
        "PATH": f"{tmp_path}:{os.environ['PATH']}", "CALLS": str(calls), "READY": str(ready),
        "ECS_CONTAINER_METADATA_URI_V4": "http://metadata", "AGENT_ROLE_NAME": "HonuaGateFaultAgent",
        "GATE_STACK_NAME": "honua-gate-42"})
    subprocess.run(["timeout", "20", "bash", "-c", f"until [[ -e {ready} ]]; do sleep 0.1; done"], check=True)
    process.send_signal(signal.SIGTERM)
    output, _ = process.communicate(timeout=20)
    create, register, start, delete, deregister = calls.read_text().splitlines()
    assert create.startswith("us-east-1 ssm create-activation --iam-role HonuaGateFaultAgent --registration-limit 1 --expiration-date 2")
    for tag in ("Key=HonuaGate,Value=true", "Key=honua:chaos-target,Value=true",
                "Key=honua:stack-name,Value=honua-gate-42", f"Key=ECS_TASK_ARN,Value={TASK_ARN}"):
        assert f" {tag}" in create
    assert register == "agent -register -id act-1 -code code-1 -region us-east-1" and start == "agent "
    assert delete == "us-east-1 ssm delete-activation --activation-id act-1"
    assert deregister == "us-east-1 ssm deregister-managed-instance --instance-id mi-1"
    assert b"code-1" not in output
