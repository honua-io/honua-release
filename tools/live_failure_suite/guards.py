"""Shared safety-guard primitives for live failure suite injectors."""

from __future__ import annotations

import re

from .models import GATE_STACK_NAME_RE

STACK_ID_RE = re.compile(r"^arn:(aws[a-z-]*):cloudformation:([a-z0-9-]+):([0-9]{12}):stack/([^/]+)/[^/]+$")


class InjectionGuardError(ValueError):
    """Raised when a stack or experiment target violates safety scoping."""


def validate_stack_name(stack_name: str) -> None:
    if not GATE_STACK_NAME_RE.fullmatch(stack_name):
        raise InjectionGuardError(
            f"Refusing non-gate stack '{stack_name}'; must match {GATE_STACK_NAME_RE.pattern}"
        )
