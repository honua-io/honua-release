"""Tag-scoped fault injection request builders and execution guards."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .models import (
    CHAOS_CASE_TAG_KEY,
    CHAOS_TARGET_TAG_KEY,
    CHAOS_TARGET_TAG_VALUE,
    FIS_TEMPLATE_ROLE_TAG_VALUE,
    GATE_STACK_NAME_RE,
    GATE_TAG_KEY,
    GATE_TAG_VALUE,
    IMAGE_DIGEST_RE,
    STACK_NAME_TAG_KEY,
    STACK_ROLE_TAG_KEY,
    WARM_STACK_ROLE_TAG_VALUE,
    CaseSpec,
)


class InjectionGuardError(ValueError):
    """Raised when a stack or experiment target violates safety scoping."""


@dataclass(frozen=True)
class TargetContext:
    stack_name: str
    region: str
    fis_template_prefix: str = ""
    good_image_digest: str = ""
    bad_image_digest: str = ""
    client_token: str = ""

    def required_stack_tags(self) -> dict[str, str]:
        return {
            GATE_TAG_KEY: GATE_TAG_VALUE,
            CHAOS_TARGET_TAG_KEY: CHAOS_TARGET_TAG_VALUE,
            STACK_NAME_TAG_KEY: self.stack_name,
            STACK_ROLE_TAG_KEY: WARM_STACK_ROLE_TAG_VALUE,
        }

    def required_fis_target_tags(self) -> dict[str, str]:
        return {
            GATE_TAG_KEY: GATE_TAG_VALUE,
            CHAOS_TARGET_TAG_KEY: CHAOS_TARGET_TAG_VALUE,
            STACK_NAME_TAG_KEY: self.stack_name,
        }

    def fis_prefix(self) -> str:
        return self.fis_template_prefix or self.stack_name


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


def resolve_fis_template_id(
    aws: Callable[..., dict[str, Any]],
    spec: CaseSpec,
    context: TargetContext,
) -> str:
    validate_stack_name(context.stack_name)
    suffix = str(spec.injection.parameters.get("templateSuffix", ""))
    expected_name = f"{context.fis_prefix()}-{suffix}"
    response = aws("fis", "list-experiment-templates")
    for item in response.get("experimentTemplates") or []:
        tags = item.get("tags") or {}
        if _matches_fis_template(tags, spec, context):
            template_id = str(item.get("id", ""))
            if template_id:
                return template_id
    raise InjectionGuardError(f"No tagged FIS experiment template found for '{expected_name}'")


def _matches_fis_template(
    tags: dict[str, Any],
    spec: CaseSpec,
    context: TargetContext,
) -> bool:
    expected_name = f"{context.fis_prefix()}-{spec.injection.parameters.get('templateSuffix', '')}"
    if tags.get(GATE_TAG_KEY) != GATE_TAG_VALUE:
        return False
    if tags.get(CHAOS_TARGET_TAG_KEY) != CHAOS_TARGET_TAG_VALUE:
        return False
    if tags.get(STACK_NAME_TAG_KEY) != context.stack_name:
        return False
    if tags.get(STACK_ROLE_TAG_KEY) != FIS_TEMPLATE_ROLE_TAG_VALUE:
        return False
    return tags.get(CHAOS_CASE_TAG_KEY) == spec.case_id or tags.get("Name") == expected_name


def build_fis_start_command(
    template_id: str,
    spec: CaseSpec,
    context: TargetContext,
) -> tuple[str, ...]:
    if not template_id:
        raise InjectionGuardError("FIS template_id must be non-empty")
    if not context.client_token:
        raise InjectionGuardError("FIS client_token must be non-empty")
    tags = ",".join(
        f"{key}={value}"
        for key, value in (
            (GATE_TAG_KEY, GATE_TAG_VALUE),
            (CHAOS_TARGET_TAG_KEY, CHAOS_TARGET_TAG_VALUE),
            (STACK_NAME_TAG_KEY, context.stack_name),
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
        _require_digest(context.good_image_digest, "good_image_digest")
        return [f"ParameterKey=ServerImageDigest,ParameterValue={context.good_image_digest}"]
    if change_kind == "bad_image":
        _require_digest(context.bad_image_digest, "bad_image_digest")
        return [f"ParameterKey=ServerImageDigest,ParameterValue={context.bad_image_digest}"]
    if change_kind == "good_config":
        return ["ParameterKey=ReadinessProbeTimeoutSeconds,ParameterValue=10"]
    if change_kind == "bad_config":
        return ["ParameterKey=ReadinessProbeTimeoutSeconds,ParameterValue=-1"]
    param_key = str(spec.injection.parameters.get("parameterKey", ""))
    if param_key:
        return [f"ParameterKey={param_key},ParameterValue=rotate-{context.client_token}"]
    raise InjectionGuardError(f"Unsupported changeKind for case '{spec.case_id}'")


def _require_digest(digest: str, label: str) -> None:
    if not IMAGE_DIGEST_RE.fullmatch(digest):
        raise InjectionGuardError(f"{label} must match sha256:<64 lowercase hex>")


def build_create_change_set_command(
    spec: CaseSpec,
    context: TargetContext,
    change_set_name: str,
) -> tuple[str, ...]:
    validate_stack_name(context.stack_name)
    params = build_change_set_parameters(spec, context)
    return (
        "cloudformation",
        "create-change-set",
        "--stack-name",
        context.stack_name,
        "--change-set-name",
        change_set_name,
        "--use-previous-template",
        "--change-set-type",
        "UPDATE",
        "--on-stack-failure",
        "ROLLBACK",
        "--parameters",
        *params,
    )


def verify_target_before_injection(
    aws: Callable[..., dict[str, Any]],
    spec: CaseSpec,
    context: TargetContext,
) -> dict[str, Any]:
    validate_stack_name(context.stack_name)
    stacks = aws("cloudformation", "describe-stacks", "--stack-name", context.stack_name).get("Stacks") or []
    if len(stacks) != 1:
        raise InjectionGuardError(f"Expected exactly one stack named '{context.stack_name}'")
    stack = stacks[0]
    required = {**spec.injection.target_scope, **context.required_stack_tags()}
    validate_stack_tags(stack, required)
    return stack
