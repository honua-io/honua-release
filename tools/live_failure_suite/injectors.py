"""Tag-scoped fault injection request builders and execution guards."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import re
from typing import Any, Callable, Sequence

from launch_stack_aws import STACK_CAPABILITIES

from .aws_calls import all_pages
from .models import (
    CHAOS_CASE_TAG_KEY,
    CHAOS_TARGET_TAG_KEY,
    CHAOS_TARGET_TAG_VALUE,
    DB_PASSWORD_GENERATION_RE,
    EPHEMERAL_STACK_ROLE_TAG_VALUE,
    GATE_STACK_NAME_RE,
    GATE_TAG_KEY,
    GATE_TAG_VALUE,
    IMAGE_URI_RE,
    LIFECYCLE_EPHEMERAL_TAG_VALUE,
    LIFECYCLE_TAG_KEY,
    MAX_BAKE_WINDOW_MINUTES,
    MIN_BAKE_WINDOW_MINUTES,
    QUALIFICATION_TAG_KEY,
    QUALIFICATION_TAG_VALUE,
    STACK_NAME_TAG_KEY,
    STACK_ROLE_TAG_KEY,
    STACK_VARIANT_TAG_KEY,
    CaseSpec,
    StackVariant,
)


STACK_ID_RE = re.compile(r"^arn:(aws[a-z-]*):cloudformation:([a-z0-9-]+):([0-9]{12}):stack/([^/]+)/[^/]+$")
MISSING_WEBHOOK_SECRET = "honua-gate-missing-webhook-AbC123"


class InjectionGuardError(ValueError):
    """Raised when a stack or experiment target violates safety scoping."""


@dataclass(frozen=True)
class RollbackTriggers:
    """Alarms that undo a stack update when they fire while it runs or in the minutes after it deployed."""

    alarm_arns: tuple[str, ...] = ()
    minutes: int = 0

    def as_json(self) -> str:
        """Sent even when empty: a stack otherwise keeps the triggers of its previous update."""
        return json.dumps({
            "RollbackTriggers": [{"Arn": arn, "Type": "AWS::CloudWatch::Alarm"} for arn in self.alarm_arns],
            "MonitoringTimeInMinutes": self.minutes,
        })


NO_ROLLBACK_TRIGGERS = RollbackTriggers()


@dataclass(frozen=True)
class TargetContext:
    stack_name: str
    region: str
    stack_variant: StackVariant = StackVariant.STANDARD
    good_image_uri: str = ""
    bad_image_uri: str = ""
    client_token: str = ""
    existing_parameters: tuple[dict[str, Any], ...] | None = None
    stack_id: str = ""
    attempt: int = 1

    def for_attempt(self, number: int) -> TargetContext:
        """A repeated fault needs a token of its own: AWS answers a used one with the experiment it started before."""
        return self if number == 1 else replace(self, attempt=number, client_token=f"{self.client_token}-a{number}")

    def required_stack_tags(self) -> dict[str, str]:
        return {
            GATE_TAG_KEY: GATE_TAG_VALUE,
            QUALIFICATION_TAG_KEY: QUALIFICATION_TAG_VALUE,
            CHAOS_TARGET_TAG_KEY: CHAOS_TARGET_TAG_VALUE,
            STACK_NAME_TAG_KEY: self.stack_name,
            STACK_ROLE_TAG_KEY: EPHEMERAL_STACK_ROLE_TAG_VALUE,
            LIFECYCLE_TAG_KEY: LIFECYCLE_EPHEMERAL_TAG_VALUE,
            STACK_VARIANT_TAG_KEY: self.stack_variant.value,
        }

    def required_fis_target_tags(self, spec: CaseSpec | None = None) -> dict[str, str]:
        tags = {
            GATE_TAG_KEY: GATE_TAG_VALUE,
            CHAOS_TARGET_TAG_KEY: CHAOS_TARGET_TAG_VALUE,
            STACK_NAME_TAG_KEY: self.stack_name,
        }
        if spec is not None and spec.required_stack_variant is not None:
            tags[STACK_VARIANT_TAG_KEY] = spec.required_stack_variant.value
        return tags

    def required_fis_template_tags(self, spec: CaseSpec) -> dict[str, str]:
        """Only tags the experiments stack itself does not set differently: a stack's tag replaces a template's own."""
        return {
            **self.required_fis_target_tags(),
            STACK_VARIANT_TAG_KEY: self.stack_variant.value,
            CHAOS_CASE_TAG_KEY: spec.case_id,
        }


def validate_case_variant(spec: CaseSpec, stack_variant: StackVariant) -> None:
    if spec.required_stack_variant is not None and stack_variant is not spec.required_stack_variant:
        raise InjectionGuardError(
            f"Case '{spec.case_id}' requires stack variant '{spec.required_stack_variant.value}', "
            f"got '{stack_variant.value}'"
        )


def validate_case_images(spec: CaseSpec, good_image_uri: str, bad_image_uri: str) -> None:
    """Refuse a missing image while planning, before an install is paid for."""
    change_kind = spec.injection.parameters.get("changeKind")
    if change_kind == "good_image":
        _require_image_uri(good_image_uri, "good_image_uri")
    if change_kind == "bad_image":
        _require_image_uri(bad_image_uri, "bad_image_uri")


def validate_bake_window_minutes(minutes: int) -> None:
    if isinstance(minutes, bool) or not isinstance(minutes, int):
        raise InjectionGuardError("bake_window_minutes must be an integer")
    if not (MIN_BAKE_WINDOW_MINUTES <= minutes <= MAX_BAKE_WINDOW_MINUTES):
        raise InjectionGuardError(
            f"bake_window_minutes must be between {MIN_BAKE_WINDOW_MINUTES} and {MAX_BAKE_WINDOW_MINUTES}"
        )


def validate_stack_name(stack_name: str) -> None:
    if not GATE_STACK_NAME_RE.fullmatch(stack_name):
        raise InjectionGuardError(
            f"Refusing non-gate stack '{stack_name}'; must match {GATE_STACK_NAME_RE.pattern}"
        )


def validate_stack_tags(stack: dict[str, Any], required_tags: dict[str, str] | None = None) -> None:
    tags = {
        str(item.get("Key", "")): str(item.get("Value", ""))
        for item in (stack.get("Tags") or [])
        if isinstance(item, dict)
    }
    expected = required_tags or {
        GATE_TAG_KEY: GATE_TAG_VALUE,
        CHAOS_TARGET_TAG_KEY: CHAOS_TARGET_TAG_VALUE,
    }
    for key, value in expected.items():
        if tags.get(key) != value:
            raise InjectionGuardError(f"Target stack missing required tag {key}={value}")


def validate_fis_template_scope(template: dict[str, Any], required_tags: dict[str, str]) -> None:
    targets = template.get("targets") or {}
    if not isinstance(targets, dict) or not targets:
        raise InjectionGuardError("FIS template defines no targets")
    for name, target in targets.items():
        resource_tags = target.get("resourceTags") or {}
        if not isinstance(resource_tags, dict):
            raise InjectionGuardError(f"FIS target '{name}' has invalid resourceTags")
        for key, value in required_tags.items():
            if resource_tags.get(key) != value:
                raise InjectionGuardError(
                    f"FIS target '{name}' missing required scope tag {key}={value}"
                )


def validate_fis_template_safety(template: dict[str, Any], spec: CaseSpec, context: TargetContext) -> None:
    """Refuse a template that reaches past the stack, does something else, or has no alarm to stop it."""
    validate_fis_template_scope(template, context.required_fis_target_tags(spec))
    actions = list((template.get("actions") or {}).values())
    if [action.get("actionId") for action in actions] != [spec.injection.action_id]:
        raise InjectionGuardError(f"FIS template must run exactly one '{spec.injection.action_id}' action")
    if spec.injection.parameters.get("forceFailover") and (
        (actions[0].get("parameters") or {}).get("forceFailover") != "true"
    ):
        raise InjectionGuardError("FIS template reboots the database without forcing a failover")
    selections = {target.get("selectionMode") for target in template["targets"].values()}
    if spec.injection.action_id == "aws:ecs:stop-task" and selections != {"COUNT(1)"}:
        raise InjectionGuardError("FIS template must stop exactly one task")
    stop_conditions = template.get("stopConditions") or []
    if not stop_conditions or any(
        item.get("source") != "aws:cloudwatch:alarm" or not item.get("value") for item in stop_conditions
    ):
        raise InjectionGuardError("FIS template must stop on CloudWatch alarms")


def resolve_fis_template(
    aws: Callable[..., dict[str, Any]],
    spec: CaseSpec,
    context: TargetContext,
) -> tuple[str, dict[str, Any]]:
    """The id and content of the one template tagged for this stack and case."""
    validate_stack_name(context.stack_name)
    validate_case_variant(spec, context.stack_variant)
    required = context.required_fis_template_tags(spec)
    listed = all_pages(aws, ("fis", "list-experiment-templates"), "experimentTemplates")
    matches = [str(item["id"]) for item in listed if item.get("id") and not _differing_tags(item, required)]
    if len(matches) != 1:
        raise InjectionGuardError(_unresolved_template(listed, required, len(matches)))
    template = aws("fis", "get-experiment-template", "--id", matches[0]).get("experimentTemplate") or {}
    validate_fis_template_safety(template, spec, context)
    return matches[0], template


def _differing_tags(template: dict[str, Any], required: dict[str, str]) -> dict[str, Any]:
    """The required tags this template carries with another value, or not at all."""
    tags = template.get("tags") or {}
    return {key: tags.get(key) for key, value in required.items() if tags.get(key) != value}


def _unresolved_template(listed: list[dict[str, Any]], required: dict[str, str], found: int) -> str:
    """What was searched for and what AWS showed, so that the summary alone explains the refusal."""
    searched = ", ".join(f"{key}={value}" for key, value in required.items())
    message = f"Expected one FIS experiment template, found {found} of {len(listed)} listed, with tags {searched}"
    if not listed:
        return f"{message}; AWS listed no experiment template at all"
    near = [
        f"{item.get('id')} has " + ", ".join(f"{key}={value or '(none)'}" for key, value in differing.items())
        for item in listed
        if (differing := _differing_tags(item, required)) and STACK_NAME_TAG_KEY not in differing
    ]
    if near:
        return f"{message}; of this stack's own, {'; '.join(near)}"
    return message if found else f"{message}; none names this stack"


def build_fis_start_command(
    template_id: str,
    spec: CaseSpec,
    context: TargetContext,
) -> tuple[str, ...]:
    if not template_id:
        raise InjectionGuardError("FIS template_id must be non-empty")
    if not context.client_token:
        raise InjectionGuardError("FIS client_token must be non-empty")
    validate_case_variant(spec, context.stack_variant)
    tags = ",".join(
        f"{key}={value}"
        for key, value in (
            (GATE_TAG_KEY, GATE_TAG_VALUE),
            (CHAOS_TARGET_TAG_KEY, CHAOS_TARGET_TAG_VALUE),
            (STACK_NAME_TAG_KEY, context.stack_name),
            (STACK_VARIANT_TAG_KEY, context.stack_variant.value),
            (CHAOS_CASE_TAG_KEY, spec.case_id),
        )
    )
    return (
        "fis",
        "start-experiment",
        "--experiment-template-id",
        template_id,
        "--client-token",
        context.client_token,
        "--tags",
        tags,
    )


def build_change_set_parameters(spec: CaseSpec, context: TargetContext) -> list[str]:
    change_kind = str(spec.injection.parameters.get("changeKind", ""))
    if change_kind == "good_image":
        _require_image_uri(context.good_image_uri, "good_image_uri")
        return [f"ParameterKey=ServerImageUri,ParameterValue={context.good_image_uri}"]
    if change_kind == "bad_image":
        _require_image_uri(context.bad_image_uri, "bad_image_uri")
        return [f"ParameterKey=ServerImageUri,ParameterValue={context.bad_image_uri}"]
    if change_kind == "good_config":
        return ["ParameterKey=WatchdogMode,ParameterValue=NotifyOnly"]
    if change_kind == "bad_config":
        return [f"ParameterKey=FeatureChangeWebhookSecretArn,ParameterValue={_missing_secret_arn(context)}"]
    param_key = str(spec.injection.parameters.get("parameterKey", ""))
    if param_key == "ApplicationDatabasePasswordGeneration":
        value = f"rotate-{context.client_token}"
        if not DB_PASSWORD_GENERATION_RE.fullmatch(value):
            raise InjectionGuardError(
                f"{param_key} value '{value}' must match {DB_PASSWORD_GENERATION_RE.pattern}"
            )
        return [f"ParameterKey={param_key},ParameterValue={value}"]
    if param_key == "QualificationFault":
        return [f"ParameterKey={param_key},ParameterValue={spec.injection.parameters['parameterValue']}"]
    raise InjectionGuardError(f"Unsupported changeKind for case '{spec.case_id}'")


def _missing_secret_arn(context: TargetContext) -> str:
    """A well-formed ARN the template accepts, for a secret that does not exist in the stack's own account."""
    match = STACK_ID_RE.fullmatch(context.stack_id)
    if match is None or match.group(4) != context.stack_name:
        raise InjectionGuardError("TargetContext.stack_id must be the target stack's ARN")
    partition, region, account, _ = match.groups()
    return f"arn:{partition}:secretsmanager:{region}:{account}:secret:{MISSING_WEBHOOK_SECRET}"


def _require_image_uri(uri: str, label: str) -> None:
    if not IMAGE_URI_RE.fullmatch(uri):
        raise InjectionGuardError(f"{label} must match <repository>@sha256:<64 lowercase hex>")


def _merge_previous_parameters(
    overrides: list[str],
    existing_parameters: Sequence[dict[str, Any]],
) -> list[str]:
    override_keys = {
        entry.split(",", 1)[0].removeprefix("ParameterKey=")
        for entry in overrides
    }
    existing_keys = {
        str(item.get("ParameterKey", ""))
        for item in existing_parameters
        if isinstance(item, dict) and item.get("ParameterKey")
    }
    merged = list(overrides)
    for key in sorted(existing_keys - override_keys):
        merged.append(f"ParameterKey={key},UsePreviousValue=true")
    return merged


@dataclass(frozen=True)
class ChangeSetRequest:
    name: str
    rollback: RollbackTriggers = NO_ROLLBACK_TRIGGERS


def build_create_change_set_command(
    spec: CaseSpec,
    context: TargetContext,
    change_set: ChangeSetRequest,
) -> tuple[str, ...]:
    validate_stack_name(context.stack_name)
    if not context.existing_parameters:
        raise InjectionGuardError(
            "TargetContext.existing_parameters must be populated from describe-stacks before building a change set"
        )
    params = _merge_previous_parameters(
        build_change_set_parameters(spec, context), context.existing_parameters
    )
    return (
        "cloudformation",
        "create-change-set",
        "--stack-name",
        context.stack_id or context.stack_name,
        "--change-set-name",
        change_set.name,
        "--use-previous-template",
        "--change-set-type",
        "UPDATE",
        "--on-stack-failure",
        "ROLLBACK",
        "--rollback-configuration",
        change_set.rollback.as_json(),
        "--capabilities",
        *STACK_CAPABILITIES,
        "--parameters",
        *params,
    )


def _validate_stack_variant_parameter(stack: dict[str, Any], expected: str) -> None:
    params = {
        str(item.get("ParameterKey", "")): str(item.get("ParameterValue", ""))
        for item in (stack.get("Parameters") or [])
        if isinstance(item, dict)
    }
    if "StackVariant" in params and params["StackVariant"] != expected:
        raise InjectionGuardError(
            f"Target stack StackVariant parameter '{params['StackVariant']}' "
            f"does not match required '{expected}'"
        )


def verify_target_before_injection(
    aws: Callable[..., dict[str, Any]],
    spec: CaseSpec,
    context: TargetContext,
) -> dict[str, Any]:
    validate_stack_name(context.stack_name)
    validate_case_variant(spec, context.stack_variant)
    stacks = aws("cloudformation", "describe-stacks", "--stack-name", context.stack_name).get("Stacks") or []
    if len(stacks) != 1:
        raise InjectionGuardError(f"Expected exactly one stack named '{context.stack_name}'")
    stack = stacks[0]
    required = {**spec.injection.target_scope, **context.required_stack_tags()}
    validate_stack_tags(stack, required)
    expected_variant = (
        spec.required_stack_variant.value
        if spec.required_stack_variant is not None
        else context.stack_variant.value
    )
    _validate_stack_variant_parameter(stack, expected_variant)
    return stack
