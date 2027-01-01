"""Only the gate's own copy of the template carries the agent that can kill the server, and nothing else in it changes."""

from __future__ import annotations

import copy
import datetime as dt
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import signal
import subprocess
from types import SimpleNamespace

import pytest

from gate_lane_role_fake import as_gate_lane
import live_failure_stack
from live_failure_suite import cli, fault_agent
from live_failure_suite.assertions import observation_from_dict
from live_failure_suite.cases import CASES
from live_failure_suite.evaluator import evaluate_case
from live_failure_suite.injectors import InjectionGuardError, TargetContext, verify_target_before_injection
from live_failure_suite.models import StackVariant
from live_failure_suite.suite_runner import SuiteRun
from runs_itself_install import InstallConfig
from tools.live_failure_fakes import RUN_ID, STACK_ID, STACK_NAME, FakeAws, World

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
    assert re.fullmatch(r"public\.ecr\.aws/[a-z/-]+@sha256:[0-9a-f]{64}", agent["Image"]) and agent["StopTimeout"] == 120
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
    assert activate["NotResource"] == {"Fn::Sub": "arn:${AWS::Partition}:*:*:*:*/*"} and "Resource" not in activate
    assert activate["Condition"] == {"StringEquals": {
        "aws:RequestTag/HonuaGate": "true", "aws:RequestTag/honua:stack-name": STACK_NAME}}


def test_the_record_says_where_the_task_differs_from_a_customers(changed):
    record = fault_agent.evidence(gate_template(), changed)
    agent = changed["Resources"]["ServerTask"]["Properties"]["ContainerDefinitions"][-1]
    assert (record["image"], record["pulledFrom"]) == (agent["Image"], "public.ecr.aws")
    assert record["serverSecrets"] == ["HONUA_ADMIN_PASSWORD"]
    assert record["secretFromOutsideTheStack"] == "the hard-kill sign-in client secret"
    places = record["differencesFromCustomer"]
    assert set(places) == set(fault_agent.MEANING_OF_DIFFERENCE) and fault_agent.record_problems(record) == []
    assert places["A second container runs as root in the server's task."] == ["ServerTask.Properties.ContainerDefinitions[fault-agent].User"]
    [boundaries] = [found for text, found in places.items() if "permissions boundary" in text]
    assert boundaries == [f"{role}.Properties.PermissionsBoundary.Fn::Sub" for role in ("TaskRole", "WatchdogRole")]


def _task(template):
    return template["Resources"]["ServerTask"]["Properties"]


def _agent_statement(template):
    return template["Resources"]["TaskRole"]["Properties"]["Policies"][-1]["PolicyDocument"]["Statement"][-1]


@pytest.mark.parametrize("change", [
    lambda template: _task(template).update(Cpu="4096"),
    lambda template: _task(template)["ContainerDefinitions"][-1].update(Privileged=True),
    lambda template: _task(template)["ContainerDefinitions"][-1].update(User="1000"),
    lambda template: _task(template)["ContainerDefinitions"][1].update(Image="other"),
    lambda template: _task(template)["ContainerDefinitions"].pop(0),
    lambda template: _agent_statement(template)["Action"].append("ssm:*"),
    lambda template: template["Resources"]["TaskRole"]["Properties"]["Policies"][0].update(PolicyDocument={}),
    lambda template: template["Resources"].pop("Endpoint"),
    lambda template: template["Resources"].update(Extra={})])
def test_a_difference_that_the_record_cannot_explain_is_refused(changed, change):
    change(changed)
    with pytest.raises(fault_agent.FaultAgentError, match="cannot say what the change of"):
        fault_agent.evidence(gate_template(), changed)


def test_a_difference_that_is_gone_is_no_longer_recorded(changed):
    del _task(changed)["PidMode"]
    record = fault_agent.evidence(gate_template(), changed)
    [problem] = fault_agent.record_problems(record)
    assert "share one process list" in problem


def _judged(record):
    """A case of the hard-kill install, judged with this record of the install."""
    spec = replace(CASES["ecs_task_kill"], required_stack_variant=StackVariant.HARD_KILL)
    observation = observation_from_dict({"caseId": "ecs_task_kill", "executed": True, "faultAgent": record})
    [found] = [item for item in evaluate_case(spec, observation).assertions if item.name == "fault_agent_recorded"]
    return found


@pytest.mark.parametrize("field", fault_agent.RECORD_FIELDS)
def test_evidence_without_a_field_of_the_record_is_refused(changed, field):
    record = fault_agent.evidence(gate_template(), changed)
    assert _judged(record).passed
    assert not _judged({**record, field: None}).passed and field in _judged({**record, field: None}).detail
    del record[field]
    assert not _judged(record).passed


@pytest.mark.parametrize("meaning", fault_agent.MEANING_OF_DIFFERENCE)
def test_evidence_without_one_of_the_differences_is_refused(changed, meaning):
    record = fault_agent.evidence(gate_template(), changed)
    del record["differencesFromCustomer"][meaning]
    assert not _judged(record).passed and meaning in _judged(record).detail


@pytest.mark.parametrize("record, problem", [
    (None, "no record of its fault agent"),
    ({"image": f"{fault_agent.AGENT_REPOSITORY}:latest"}, "not the pinned one")])
def test_evidence_without_a_record_or_with_another_image_is_refused(record, problem):
    assert not _judged(record).passed and problem in _judged(record).detail


def test_a_run_judges_with_the_record_that_the_install_left(tmp_path, monkeypatch):
    seen = []
    journal = tmp_path / "stacks.json"
    journal.write_text(json.dumps({"install": {"templateUrl": "https://x", "faultAgent": {"image": "a"}}}))
    monkeypatch.setattr(cli, "live_inputs", lambda *_: None)
    monkeypatch.setattr(cli, "run_live", lambda _cases, context, _inputs: seen.append(context.fault_agent) or SuiteRun())
    assert cli.main(["run", "--stack-name", STACK_NAME, "--case-set", "custom", "--cases", "ecs_task_kill", "--execute",
                     "--run-token", "a", "--harness", str(tmp_path), "--install-journal", str(journal),
                     "--out", str(tmp_path)]) == 1
    assert seen == [{"image": "a"}]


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
    ({"OidcClientSecretArn": OWN_SECRET + "\n"}, "OidcClientSecretArn"),
    ({"OidcClientSecretArn": SIGN_IN["HONUA_GATE_OIDC_CLIENT_SECRET_ARN"] + OWN_SECRET}, "OidcClientSecretArn"),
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
        assert recorded["faultAgent"] == fault_agent.evidence(gate_template(), uploaded["hard-kill.yaml"])


def _verified(case, asked, tags):
    """Checks the target of a case against an install with these extra tags, as every run does before its first fault."""
    world = World()
    world.extra_stack_tags = tags
    context = TargetContext(stack_name=STACK_NAME, region="us-east-1", stack_variant=asked)
    return verify_target_before_injection(FakeAws(world), case, context)


@pytest.mark.parametrize("asked", [StackVariant.STANDARD, StackVariant.HARD_KILL])
def test_an_ordinary_case_never_runs_on_the_hard_kill_install(asked):
    with pytest.raises(InjectionGuardError):
        _verified(CASES["ecs_task_kill"], asked, fault_agent.VARIANT_TAG)
    assert _verified(CASES["ecs_task_kill"], StackVariant.STANDARD, {})


@pytest.mark.parametrize("tags", [{}, {"honua:gate-variant": "other"}])
def test_the_hard_kill_case_never_runs_on_another_install(tags):
    case = replace(CASES["ecs_task_kill"], required_stack_variant=StackVariant.HARD_KILL)
    for asked in (StackVariant.STANDARD, StackVariant.HARD_KILL):
        with pytest.raises(InjectionGuardError):
            _verified(case, asked, tags)
    assert _verified(case, StackVariant.HARD_KILL, fault_agent.VARIANT_TAG)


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
                "Key=honua:stack-name,Value=honua-gate-42", f"Key=ECS_TASK_ARN,Value={TASK_ARN}",
                "Key=FAULT_INJECTION_SIDECAR,Value=true"):
        assert f" {tag}" in create
    expires = dt.datetime.fromisoformat(re.search(r"--expiration-date (\S+)", create)[1])
    assert dt.timedelta(minutes=8) < expires - dt.datetime.now(dt.UTC) <= dt.timedelta(minutes=9)
    assert register == "agent -register -id act-1 -code code-1 -region us-east-1" and start == "agent "
    assert delete == "us-east-1 ssm delete-activation --activation-id act-1"
    assert deregister == "us-east-1 ssm deregister-managed-instance --instance-id mi-1"
    assert b"code-1" not in output
