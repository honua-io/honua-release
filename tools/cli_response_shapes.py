"""Shared JSON-shape validators for fake CLI test doubles."""
from __future__ import annotations

from typing import Any


class ShapeContractError(ValueError):
    """Raised when a fake CLI payload drifts from its expected response shape."""


def _require_mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ShapeContractError(f"{path}: expected object")
    return value


def _require_list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise ShapeContractError(f"{path}: expected list")
    return value


def _require_str(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ShapeContractError(f"{path}: expected nonempty string")
    return value


def _require_int(value: Any, path: str) -> int:
    if type(value) is not int:
        raise ShapeContractError(f"{path}: expected integer")
    return value


def validate_gh_run_list_item(payload: Any) -> None:
    item = _require_mapping(payload, "gh.run_list_item")
    _require_int(item.get("databaseId"), "gh.run_list_item.databaseId")
    _require_str(item.get("status"), "gh.run_list_item.status")


def validate_ecs_describe_services(payload: Any) -> None:
    root = _require_mapping(payload, "ecs.describe_services")
    services = _require_list(root.get("services"), "ecs.describe_services.services")
    for idx, entry in enumerate(services):
        svc = _require_mapping(entry, f"ecs.describe_services.services[{idx}]")
        _require_str(svc.get("taskDefinition"), f"ecs.describe_services.services[{idx}].taskDefinition")
        _require_int(svc.get("desiredCount"), f"ecs.describe_services.services[{idx}].desiredCount")


def validate_ecs_describe_task_definition(payload: Any) -> None:
    root = _require_mapping(payload, "ecs.describe_task_definition")
    task_def = _require_mapping(root.get("taskDefinition"), "ecs.describe_task_definition.taskDefinition")
    runtime = _require_mapping(task_def.get("runtimePlatform"), "taskDefinition.runtimePlatform")
    _require_str(runtime.get("cpuArchitecture"), "taskDefinition.runtimePlatform.cpuArchitecture")
    containers = _require_list(task_def.get("containerDefinitions"), "taskDefinition.containerDefinitions")
    if not containers:
        raise ShapeContractError("taskDefinition.containerDefinitions: expected nonempty list")
    for idx, entry in enumerate(containers):
        container = _require_mapping(entry, f"taskDefinition.containerDefinitions[{idx}]")
        _require_str(container.get("image"), f"taskDefinition.containerDefinitions[{idx}].image")


def validate_rds_describe_db_instances(payload: Any) -> None:
    root = _require_mapping(payload, "rds.describe_db_instances")
    instances = _require_list(root.get("DBInstances"), "rds.describe_db_instances.DBInstances")
    for idx, entry in enumerate(instances):
        inst = _require_mapping(entry, f"rds.describe_db_instances.DBInstances[{idx}]")
        _require_str(inst.get("DBInstanceIdentifier"), f"DBInstances[{idx}].DBInstanceIdentifier")
        _require_str(inst.get("DBInstanceStatus"), f"DBInstances[{idx}].DBInstanceStatus")
        _require_str(inst.get("Engine"), f"DBInstances[{idx}].Engine")


def validate_cfn_describe_stacks(payload: Any) -> None:
    root = _require_mapping(payload, "cfn.describe_stacks")
    stacks = _require_list(root.get("Stacks"), "cfn.describe_stacks.Stacks")
    for idx, entry in enumerate(stacks):
        stack = _require_mapping(entry, f"cfn.describe_stacks.Stacks[{idx}]")
        _require_str(stack.get("StackName"), f"Stacks[{idx}].StackName")
        _require_str(stack.get("StackStatus"), f"Stacks[{idx}].StackStatus")
        _require_list(stack.get("Parameters"), f"Stacks[{idx}].Parameters")


def validate_sqs_receive_message(payload: Any) -> None:
    root = _require_mapping(payload, "sqs.receive_message")
    messages = _require_list(root.get("Messages"), "sqs.receive_message.Messages")
    for idx, entry in enumerate(messages):
        msg = _require_mapping(entry, f"sqs.receive_message.Messages[{idx}]")
        _require_str(msg.get("Body"), f"Messages[{idx}].Body")
        _require_str(msg.get("ReceiptHandle"), f"Messages[{idx}].ReceiptHandle")


VALIDATORS = {
    "gh.run_list_item": validate_gh_run_list_item,
    "aws.ecs_describe_services": validate_ecs_describe_services,
    "aws.ecs_describe_task_definition": validate_ecs_describe_task_definition,
    "aws.rds_describe_db_instances": validate_rds_describe_db_instances,
    "aws.cfn_describe_stacks": validate_cfn_describe_stacks,
    "aws.sqs_receive_message": validate_sqs_receive_message,
}


def validate_shape(shape_name: str, payload: Any) -> None:
    validator = VALIDATORS.get(shape_name)
    if validator is None:
        raise ShapeContractError(f"unknown CLI response shape: {shape_name}")
    validator(payload)
