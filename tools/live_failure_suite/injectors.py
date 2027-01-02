"""Tag-scoped fault injection request builders and execution guards."""

from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import Any, Callable

from .aws_calls import all_pages
from .fault_agent import VARIANT_TAG
from .installer_update import UpdateRequest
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


KILL_ACTION = "aws:ecs:task-kill-process"
ONE_TASK_ACTIONS = frozenset({"aws:ecs:stop-task", KILL_ACTION})


class InjectionGuardError(ValueError):
    """Raised when a stack or experiment target violates safety scoping."""


@dataclass(frozen=True)
class TargetContext:
    stack_name: str
    region: str
    stack_variant: StackVariant = StackVariant.STANDARD
    good_image_uri: str = ""
    bad_image_uri: str = ""
    client_token: str = ""
    stack_id: str = ""
    attempt: int = 1
    fault_agent: dict[str, Any] | None = None

    def for_attempt(self, number: int) -> TargetContext:
        """A repeated fault needs a token of its own: AWS answers a used one with the experiment it started before."""
        return self if number == 1 else replace(self, attempt=number, client_token=f"{self.client_token}-a{number}")

    def required_stack_tags(self) -> dict[str, str | None]:
        """A tag that the stack must not have is None. The hard-kill install looks like a standard one but for its tag."""
        hard_kill = self.stack_variant is StackVariant.HARD_KILL
        return {
            **{key: value if hard_kill else None for key, value in VARIANT_TAG.items()},
            GATE_TAG_KEY: GATE_TAG_VALUE,
            QUALIFICATION_TAG_KEY: QUALIFICATION_TAG_VALUE,
            CHAOS_TARGET_TAG_KEY: CHAOS_TARGET_TAG_VALUE,
            STACK_NAME_TAG_KEY: self.stack_name,
            STACK_ROLE_TAG_KEY: EPHEMERAL_STACK_ROLE_TAG_VALUE,
            LIFECYCLE_TAG_KEY: LIFECYCLE_EPHEMERAL_TAG_VALUE,
            STACK_VARIANT_TAG_KEY: self.stack_variant.template_value,
        }

    def required_fis_target_tags(self, spec: CaseSpec | None = None) -> dict[str, str]:
        tags = {
            GATE_TAG_KEY: GATE_TAG_VALUE,
            CHAOS_TARGET_TAG_KEY: CHAOS_TARGET_TAG_VALUE,
            STACK_NAME_TAG_KEY: self.stack_name,
        }
        if spec is not None and spec.required_stack_variant is not None:
            tags[STACK_VARIANT_TAG_KEY] = spec.required_stack_variant.template_value
        return tags

    def required_fis_template_tags(self, spec: CaseSpec) -> dict[str, str]:
        """Only tags the experiments stack itself does not set differently: a stack's tag replaces a template's own."""
        return {
            **self.required_fis_target_tags(),
            STACK_VARIANT_TAG_KEY: self.stack_variant.template_value,
            CHAOS_CASE_TAG_KEY: spec.case_id,
        }


def validate_case_variant(spec: CaseSpec, stack_variant: StackVariant) -> None:
    if stack_variant is StackVariant.HARD_KILL and spec.required_stack_variant is not StackVariant.HARD_KILL:
        raise InjectionGuardError(
            f"Case '{spec.case_id}' may not run on the '{stack_variant.value}' install: its task is not a customer's")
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


def validate_stack_name(stack_name: str) -> None:
    if not GATE_STACK_NAME_RE.fullmatch(stack_name):
        raise InjectionGuardError(
            f"Refusing non-gate stack '{stack_name}'; must match {GATE_STACK_NAME_RE.pattern}"
        )


def validate_stack_tags(stack: dict[str, Any], required_tags: dict[str, str | None] | None = None) -> None:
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
            problem = f"missing required tag {key}={value}" if value else f"must not have tag {key}={tags[key]}"
            raise InjectionGuardError(f"Target stack {problem}")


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
    if spec.injection.action_id == KILL_ACTION and actions[0].get("parameters") != spec.injection.parameters["action"]:
        raise InjectionGuardError("FIS template does not send SIGKILL to the server's process, so it is no kill without warning")
    selections = {target.get("selectionMode") for target in template["targets"].values()}
    if spec.injection.action_id in ONE_TASK_ACTIONS and selections != {"COUNT(1)"}:
        raise InjectionGuardError("FIS template must hit exactly one task")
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
            (STACK_VARIANT_TAG_KEY, context.stack_variant.template_value),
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


def _stack_parameter(stack: dict[str, Any] | None, key: str) -> str:
    if not stack:
        return ""
    for item in stack.get("Parameters") or []:
        if item.get("ParameterKey") == key:
            return str(item.get("ParameterValue") or "")
    return ""


def change_set_overrides(
    spec: CaseSpec,
    context: TargetContext,
    stack: dict[str, Any] | None = None,
) -> dict[str, str]:
    """The parameters this case changes, each with its new value."""
    change_kind = str(spec.injection.parameters.get("changeKind", ""))
    if change_kind == "good_image":
        _require_image_uri(context.good_image_uri, "good_image_uri")
        return {"ServerImageUri": context.good_image_uri}
    if change_kind == "bad_image":
        _require_image_uri(context.bad_image_uri, "bad_image_uri")
        return {"ServerImageUri": context.bad_image_uri}
    if change_kind == "good_config":
        return {"WatchdogMode": "NotifyOnly"}
    if change_kind == "rolling_load_config":
        current = _stack_parameter(stack, "WatchdogMode")
        return {"WatchdogMode": "Act" if current == "NotifyOnly" else "NotifyOnly"}
    if change_kind == "bad_config":
        return {"FeatureChangeWebhookSecretArn": _missing_secret_arn(context)}
    param_key = str(spec.injection.parameters.get("parameterKey", ""))
    if param_key == "ApplicationDatabasePasswordGeneration":
        value = f"rotate-{context.client_token}"
        if not DB_PASSWORD_GENERATION_RE.fullmatch(value):
            raise InjectionGuardError(
                f"{param_key} value '{value}' must match {DB_PASSWORD_GENERATION_RE.pattern}"
            )
        return {param_key: value}
    if param_key == "QualificationFault":
        return {param_key: str(spec.injection.parameters["parameterValue"])}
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


def build_update_request(spec: CaseSpec, context: TargetContext, stack: dict[str, Any]) -> UpdateRequest:
    """Change only what the case changes: a parameter or tag left out would be reset or removed by CloudFormation."""
    validate_stack_name(context.stack_name)
    existing = [item["ParameterKey"] for item in stack.get("Parameters") or []]
    if not existing:
        raise InjectionGuardError("the test stack shows no parameters, so an update cannot keep them")
    overrides = change_set_overrides(spec, replace(context, stack_id=stack["StackId"]), stack)
    kept = [{"ParameterKey": key, "UsePreviousValue": True} for key in existing if key not in overrides]
    changed = [{"ParameterKey": key, "ParameterValue": value} for key, value in overrides.items()]
    tags = [{"Key": tag["Key"], "Value": tag["Value"]} for tag in stack.get("Tags") or []
            if not tag["Key"].startswith("aws:")]
    return UpdateRequest(context.stack_name, (*changed, *kept), tuple(tags))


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
        spec.required_stack_variant.template_value
        if spec.required_stack_variant is not None
        else context.stack_variant.template_value
    )
    _validate_stack_variant_parameter(stack, expected_variant)
    return stack
