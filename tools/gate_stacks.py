"""Finding gate stacks with what the gate lane role may read: every stack's summary, and gate stacks by name or id."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from aws_listing import read_all

GATE_PREFIX = 'honua-gate-'
DELETED = 'DELETE_COMPLETE'


def listed_stacks(aws: Any, statuses: Iterable[str] = ()) -> list[dict]:
    """Summaries of every stack, nested ones included; in any status unless some are given."""
    status_filter = ['--stack-status-filter', *statuses] if statuses else []
    return read_all(aws, ('cloudformation', 'list-stacks', *status_filter), 'StackSummaries')


def listed_gate_stacks(aws: Any, statuses: Iterable[str] = ()) -> list[dict]:
    return [item for item in listed_stacks(aws, statuses) if str(item.get('StackName', '')).startswith(GATE_PREFIX)]


def live_gate_stack_names(aws: Any) -> set[str]:
    return {stack['StackName'] for stack in listed_gate_stacks(aws) if stack['StackStatus'] != DELETED}
