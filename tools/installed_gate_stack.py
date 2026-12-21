"""The gate stack a pinned AI or outcome cohort ran on, confirmed against CloudFormation.

The cohort pins harness.json: the stack name and id, the candidate it served, the phases the harness
ran and the evidence it collected. CloudFormation still describes a deleted stack by its id, so the
record is checked against the stack itself: the same name and id, the gate tag, the candidate's
server image, a completed deployment in its events, and deleted, because the harness's last phase
removes it. Nothing here creates, changes or deletes a stack.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Any

from gate_stack_session import SessionError, aws_json
from launch_stack_observations import ObservationError, one, require
from outcome_eval import confined, digest

HARNESS_RECORD = "harness.json"
GATE_TAG = {"Key": "HonuaGate", "Value": "true"}
DELETED = "DELETE_COMPLETE"
DEPLOYED = {"CREATE_COMPLETE", "UPDATE_COMPLETE"}
STACK_ID = re.compile(r"arn:aws:cloudformation:[a-z0-9-]+:\d{12}:stack/honua-gate-[A-Za-z0-9-]+/[0-9a-f-]{36}")


def cloudformation(command: str, stack_id: str) -> dict:
    """One read-only CloudFormation call (describe-stacks, describe-stack-events) for one stack id."""
    try:
        return aws_json("cloudformation", command, "--stack-name", stack_id)
    except (OSError, subprocess.SubprocessError, SessionError) as error:
        raise ObservationError(f"CloudFormation {command} failed: {error}") from error


def reached_deployment(stack_id: str) -> bool:
    """The stack itself completed a create or update, so its services stabilized before cleanup."""
    events = cloudformation("describe-stack-events", stack_id).get("StackEvents") or []
    return any(event.get("PhysicalResourceId") == stack_id
               and event.get("ResourceType") == "AWS::CloudFormation::Stack"
               and event.get("ResourceStatus") in DEPLOYED for event in events)


def pinned_harness_record(admission: Path) -> dict:
    manifest = json.loads((admission / "cohort.json").read_text())
    require(isinstance(manifest, dict) and isinstance(manifest.get("files"), dict), "the cohort pins no files")
    pinned = manifest["files"].get(HARNESS_RECORD)
    try:
        path = confined(admission, HARNESS_RECORD)
    except (OSError, ValueError) as error:
        raise ObservationError("the cohort has no harness record") from error
    require(isinstance(pinned, str) and digest(path) == pinned, "the harness record is not the one the cohort pins")
    record = json.loads(path.read_text())
    require(isinstance(record, dict), "the harness record is not an object")
    return record


def server_image(stack: dict) -> str:
    parameters = {row.get("ParameterKey"): row.get("ParameterValue") for row in stack.get("Parameters") or []}
    return str(parameters.get("ServerImageUri") or "")


def verify_installed(admission: Path, candidate: Any) -> dict:
    """The pinned harness record, once CloudFormation confirms the stack it names served `candidate`."""
    record = pinned_harness_record(admission)
    stack_id = record.get("stackId")
    require(isinstance(stack_id, str) and STACK_ID.fullmatch(stack_id), "the harness record has no gate stack id")
    stack = one(cloudformation("describe-stacks", stack_id).get("Stacks"), "CloudFormation does not describe exactly one stack for that id")
    require(stack.get("StackId") == stack_id and stack.get("StackName") == record.get("stackName"),
            "the described stack is not the one the harness recorded")
    require(GATE_TAG in (stack.get("Tags") or []), "the described stack is not a gate stack")
    require(server_image(stack).endswith(f"@{candidate.server_digest}"),
            "the described stack did not serve the candidate's server image")
    require(stack.get("StackStatus") == DELETED, "the harness did not finish its cleanup phase")
    require(reached_deployment(stack_id), "the stack never completed its deployment")
    return record
