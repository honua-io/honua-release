"""Finding gate stacks with what the gate lane role may read: every stack's summary, and gate stacks by name or id."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

GATE_PREFIX = 'honua-gate-'
DELETED = 'DELETE_COMPLETE'


def listed_stacks(aws: Any, statuses: Iterable[str] = ()) -> list[dict]:
    """Summaries of every stack, nested ones included; in any status unless some are given."""
    status_filter = ['--stack-status-filter', *statuses] if statuses else []
    stacks: list[dict] = []
    token = None
    while True:
        page = aws('cloudformation', 'list-stacks', *status_filter, *(['--next-token', token] if token else []))
        stacks += page.get('StackSummaries', [])
        token = page.get('NextToken')
        if not token:
            return stacks


def listed_gate_stacks(aws: Any, statuses: Iterable[str] = ()) -> list[dict]:
    return [item for item in listed_stacks(aws, statuses) if str(item.get('StackName', '')).startswith(GATE_PREFIX)]


def live_gate_stack_names(aws: Any) -> set[str]:
    return {stack['StackName'] for stack in listed_gate_stacks(aws) if stack['StackStatus'] != DELETED}
