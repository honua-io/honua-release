"""Adds the AWS agent to the gate's copy of the template, so that AWS FIS can kill the server without warning.

FIS reaches a process in a Fargate task only through an agent container in that task. A customer's template has none, so
only the install of the hard-kill case is made from this copy."""

from __future__ import annotations

import copy
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
from typing import Any, Iterator

AGENT_CONTAINER = "fault-agent"
SERVER_CONTAINER = "honua"
AGENT_REPOSITORY = "public.ecr.aws/amazon-ssm-agent/amazon-ssm-agent"
# Version 3.3.5828.0, which AWS publishes for ARM64 too.
AGENT_IMAGE = f"{AGENT_REPOSITORY}@sha256:386d849ecb26b5257cb9a562f575d083c1d7ca5368cc79b4bca18ca07d047beb"
AGENT_SCRIPT = Path(__file__).with_suffix(".sh")
AGENT_STOP_SECONDS = 120
AGENT_ROLE_NAME = "HonuaGateFaultAgent"
SHARED_BOUNDARY = "HonuaGateWorkloadBoundary"
HARD_KILL_BOUNDARY = "HonuaGateFaultWorkloadBoundary"
VARIANT_TAG = {"honua:gate-variant": "hard-kill"}
ACTIVATE = "ssm:CreateActivation"
CLIENT_SECRET_PARAMETER = "OidcClientSecretArn"
# Secrets Manager ends the ARN of a secret with a dash and six characters.
HARD_KILL_CLIENT_SECRET = re.compile(
    r"arn:aws[a-z-]*:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:honua-gate/idp/hard-kill-[A-Za-z0-9]{6}")
OUTSIDE_SECRET = "the hard-kill sign-in client secret"
RECORD_FIELDS = ("image", "pulledFrom", "differencesFromCustomer", "serverSecrets", "secretFromOutsideTheStack")
TASK_DEFINITION = "AWS::ECS::TaskDefinition"
ROLE = "AWS::IAM::Role"
POLICY_TYPES = frozenset({ROLE, "AWS::IAM::ManagedPolicy", "AWS::IAM::Policy", "AWS::IAM::RolePolicy"})

AGENT_IN_TASK = rf"^ServerTask\.Properties\.ContainerDefinitions\[{AGENT_CONTAINER}\]\."
AGENT_RIGHTS = rf"^TaskRole\.Properties\.Policies\[{AGENT_CONTAINER}\]\."
# Every way in which the changed copy may differ from the customer's template, as "place=value", and what it means for
# the tested task. A difference that fits none of them is refused, so the record cannot fall behind the change.
MEANING_OF_DIFFERENCE = {
    "A second container runs as root in the server's task.": AGENT_IN_TASK + r"User=0:0$",
    "The second container shares the task's CPU and memory. It registers the task with Systems Manager when it starts, "
    "and downloads packages for that.":
        AGENT_IN_TASK + r"(Name|Image|Essential|StopTimeout|LogConfiguration|EntryPoint|Command|Environment)\b.*=",
    "All containers of the task share one process list: the server's first process is not number 1, and the agent can "
    "see the server's processes, their memory and their environment.": r"^ServerTask\.Properties\.PidMode=task$",
    "Fault injection is turned on in the task definition.": r"^ServerTask\.Properties\.EnableFaultInjection=True$",
    f"The task's role may also create and tag an activation, and pass {AGENT_ROLE_NAME} to Systems Manager.":
        AGENT_RIGHTS + r"(PolicyName=|PolicyDocument\.(Version=|Statement\[\d+\]\.(Effect=|(Not)?Resource\b|Condition\b|"
        r"Action(\[\d+\])?=(iam:PassRole|ssm:CreateActivation|ssm:AddTagsToResource)$)))",
    "The roles of the install have a second permissions boundary, which allows those three rights and no Batch jobs.":
        rf"^\w+\.Properties\.PermissionsBoundary\b.*=.*/{HARD_KILL_BOUNDARY}$",
}


class FaultAgentError(ValueError):
    """The template cannot take the agent, or carries what only the gate's copy may carry."""


def add_fault_agent(template: dict[str, Any], stack_name: str) -> dict[str, Any]:
    """A copy of the gate's template in which the server's task carries the agent for this one stack."""
    found = kill_access(template)
    if found:
        raise FaultAgentError(f"the template already has {'; '.join(found)}")
    changed = copy.deepcopy(template)
    resources = changed["Resources"]
    task = resources["ServerTask"]["Properties"]
    [server] = [item for item in task["ContainerDefinitions"] if item["Name"] == SERVER_CONTAINER]
    task.update(PidMode="task", EnableFaultInjection=True)
    task["ContainerDefinitions"].append(_agent_container(server, stack_name))
    resources["TaskRole"]["Properties"]["Policies"].append(_agent_rights(stack_name))
    for name, role in _of_type(resources, {ROLE}):
        role["Properties"]["PermissionsBoundary"] = _hard_kill_boundary(name, role)
    return changed


def _agent_container(server: dict[str, Any], stack_name: str) -> dict[str, Any]:
    log = copy.deepcopy(server["LogConfiguration"])
    log["Options"]["awslogs-stream-prefix"] = AGENT_CONTAINER
    return {
        "Name": AGENT_CONTAINER, "Image": AGENT_IMAGE, "Essential": False, "User": "0:0",
        "StopTimeout": AGENT_STOP_SECONDS, "LogConfiguration": log,
        "EntryPoint": ["/bin/bash", "-c"], "Command": [AGENT_SCRIPT.read_text(encoding="utf-8")],
        "Environment": [{"Name": "AGENT_ROLE_NAME", "Value": AGENT_ROLE_NAME},
                        {"Name": "GATE_STACK_NAME", "Value": stack_name}]}


def _agent_rights(stack_name: str) -> dict[str, Any]:
    pass_role = {
        "Effect": "Allow", "Action": "iam:PassRole",
        "Resource": {"Fn::Sub": f"arn:${{AWS::Partition}}:iam::${{AWS::AccountId}}:role/{AGENT_ROLE_NAME}"},
        "Condition": {"StringEquals": {"iam:PassedToService": "ssm.amazonaws.com"}}}
    # Creating an activation has no resource. Whatever exists and can take a tag has a type/name ARN and is left out.
    activate = {
        "Effect": "Allow", "Action": [ACTIVATE, "ssm:AddTagsToResource"],
        "NotResource": {"Fn::Sub": "arn:${AWS::Partition}:*:*:*:*/*"},
        "Condition": {"StringEquals": {
            "aws:RequestTag/HonuaGate": "true", "aws:RequestTag/honua:stack-name": stack_name}}}
    return {"PolicyName": AGENT_CONTAINER,
            "PolicyDocument": {"Version": "2012-10-17", "Statement": [pass_role, activate]}}


def _hard_kill_boundary(name: str, role: dict[str, Any]) -> Any:
    boundary = json.dumps(role["Properties"].get("PermissionsBoundary"))
    if boundary.count(f"/{SHARED_BOUNDARY}\"") != 1:
        raise FaultAgentError(f"role {name} does not have the gate's shared permissions boundary")
    return json.loads(boundary.replace(SHARED_BOUNDARY, HARD_KILL_BOUNDARY))


def kill_access(template: dict[str, Any]) -> list[str]:
    """Everything in a template that would let someone reach a process of a task from outside; empty for customers."""
    found = []
    for name, task in _of_type(template["Resources"], {TASK_DEFINITION}):
        properties = task["Properties"]
        found += [f"{name}: {key}" for key in ("PidMode", "EnableFaultInjection") if properties.get(key)]
        found += [f"{name}: an agent container" for item in properties["ContainerDefinitions"]
                  if "ssm-agent" in json.dumps(item)]
    for name, resource in _of_type(template["Resources"], POLICY_TYPES):
        if any(_allows_activation(statement) for statement in _statements(resource["Properties"])):
            found.append(f"{name}: the right {ACTIVATE}")
    return found


def _of_type(resources: dict[str, Any], types: set[str] | frozenset[str]) -> list[tuple[str, dict[str, Any]]]:
    return [(name, item) for name, item in resources.items() if item.get("Type") in types]


def _statements(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if "Effect" in node:
            yield node
        for value in node.values():
            yield from _statements(value)
    elif isinstance(node, list):
        for value in node:
            yield from _statements(value)


def _allows_activation(statement: dict[str, Any]) -> bool:
    if statement["Effect"] != "Allow":
        return False
    if "NotAction" in statement:
        return not _names_activation(statement["NotAction"])
    return _names_activation(statement.get("Action"))


def _names_activation(actions: Any) -> bool:
    listed = actions if isinstance(actions, list) else [actions]
    return any(isinstance(action, str) and fnmatchcase(ACTIVATE.lower(), action.lower()) for action in listed)


def refuse_outside_secrets(parameters: dict[str, str]) -> None:
    """The agent runs as root beside the server, so the server may hold no secret that opens another install. The client
    secret of this install's own sign-in client opens nothing until a user has signed in."""
    given = sorted(name for name, value in parameters.items() if "Secret" in name and value
                   and not (name == CLIENT_SECRET_PARAMETER and HARD_KILL_CLIENT_SECRET.fullmatch(value)))
    if given:
        raise FaultAgentError(
            f"this install takes no secret from outside its stack except {OUTSIDE_SECRET}, but got {', '.join(given)}")
    if "batch" in parameters.get("OptionalFeatures", "").split(","):
        raise FaultAgentError("this install has no rights for Batch jobs, so it cannot take the feature batch")


def server_secrets(template: dict[str, Any]) -> list[str]:
    """The names of the secrets every install gives its server; an optional one comes with its parameter."""
    [server] = [item for item in template["Resources"]["ServerTask"]["Properties"]["ContainerDefinitions"]
                if item["Name"] == SERVER_CONTAINER]
    return sorted(item["Name"] for item in server.get("Secrets", []) if "Name" in item)


def evidence(customer: dict[str, Any], changed: dict[str, Any]) -> dict[str, Any]:
    """How the tested task differs from a customer's, for the record of the install."""
    [agent] = [item for item in changed["Resources"]["ServerTask"]["Properties"]["ContainerDefinitions"]
               if item["Name"] == AGENT_CONTAINER]
    return {"image": agent["Image"], "pulledFrom": agent["Image"].split("/")[0],
            "differencesFromCustomer": differences(customer, changed), "serverSecrets": server_secrets(changed),
            "secretFromOutsideTheStack": OUTSIDE_SECRET}


def differences(customer: dict[str, Any], changed: dict[str, Any]) -> dict[str, list[str]]:
    """What each difference between the two templates means, with the places where they differ."""
    found: dict[str, list[str]] = {}
    for place, value in _changes(customer["Resources"], changed["Resources"]):
        meanings = [text for text, pattern in MEANING_OF_DIFFERENCE.items()
                    if re.search(pattern, f"{place}={value}", re.DOTALL)]
        if not meanings:
            raise FaultAgentError(f"the record of the install cannot say what the change of {place} means")
        for text in meanings:
            found.setdefault(text, []).append(place)
    return found


def _changes(before: Any, after: Any, place: str = "") -> Iterator[tuple[str, Any]]:
    """Each value that is new or different, and each that is gone, with its place."""
    if after and isinstance(after, dict):
        known = before if isinstance(before, dict) else {}
        for key in {**known, **after}:
            yield from _changes(known.get(key), after.get(key), f"{place}.{key}".lstrip("."))
    elif after and isinstance(after, list):
        known_items = before if isinstance(before, list) else []
        for index in range(max(len(known_items), len(after))):
            pair = [items[index] if index < len(items) else None for items in (known_items, after)]
            named = pair[1] if isinstance(pair[1], dict) else {}
            yield from _changes(*pair, f"{place}[{named.get('Name') or named.get('PolicyName') or index}]")
    elif after != before:
        yield place, after


def record_problems(record: Any) -> list[str]:
    """What the record of a hard-kill install lacks; without it nobody can tell how its task differs from a customer's."""
    if not isinstance(record, dict):
        return ["the install has no record of its fault agent"]
    problems = [f"the record of the fault agent has no {name}" for name in RECORD_FIELDS if not record.get(name)]
    if record.get("image") != AGENT_IMAGE:
        problems.append("the recorded agent image is not the pinned one")
    given = record.get("differencesFromCustomer")
    given = given if isinstance(given, dict) else {}
    return problems + [f"the record does not say where this holds: {text}" for text in MEANING_OF_DIFFERENCE if not given.get(text)]
