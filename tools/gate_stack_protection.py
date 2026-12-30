"""Turning off a gate stack's termination protection, so that it can be deleted, and never another stack's.

An install with the default DeletionProtection=true turns on its own termination protection. Installs that people use
live in the same account, so every check here is on the stack itself and fails closed.
"""
from __future__ import annotations

import re
from typing import Any

from gate_stacks import GATE_PREFIX
from launch_stack_observations import require

GATE_STACK_ID_RE = re.compile(
    rf'arn:aws:cloudformation:[a-z0-9-]+:(?P<account>\d{{12}}):stack/(?P<name>{GATE_PREFIX}[A-Za-z0-9-]+)/[^/]+')
ROLE_ARN_RE = re.compile(r'arn:aws:iam::(?P<account>\d{12}):role/.+')


def require_disposable_gate_stack(stack: dict) -> None:
    """Refuse a stack that does not carry both tags of a gate run and a gate name, in its name and in its id."""
    name = str(stack.get('StackName', ''))
    tags = {item.get('Key'): item.get('Value') for item in stack.get('Tags') or []}
    identity = GATE_STACK_ID_RE.fullmatch(str(stack.get('StackId', '')))
    require(identity is not None and identity['name'] == name, f'{name or "The stack"} is not named as a gate stack')
    require(tags.get('HonuaGate') == 'true' and bool(tags.get('HonuaGateAttempt')),
            f'{name} does not carry the tags of a gate run')


def turn_off_termination_protection(aws: Any, stack: dict, gate_role_arn: str) -> None:
    """Do nothing to an unprotected stack. The gate's own service role says which account is the gate account."""
    if not stack.get('EnableTerminationProtection'):
        return
    require_disposable_gate_stack(stack)
    require(not stack.get('ParentId'), f'{stack["StackName"]} is nested: its parent holds the termination protection')
    role = ROLE_ARN_RE.fullmatch(gate_role_arn)
    require(role is not None and role['account'] == GATE_STACK_ID_RE.fullmatch(stack['StackId'])['account'],
            f'{stack["StackName"]} is not in the gate account')
    aws('cloudformation', 'update-termination-protection', '--no-enable-termination-protection',
        '--stack-name', stack['StackId'])
