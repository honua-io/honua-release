"""The database a drill restores next to its gate stack: how it is named, and how it is removed with the stack.

CloudFormation does not know the restored instance or the snapshot it came from, so deleting the stack leaves both.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any

from launch_stack_aws import AwsCommandError

RESTORES_DATABASE_TAG = 'honua:restores-database'
DATABASE_GONE_CODES = frozenset({'DBInstanceNotFound', 'DBInstanceNotFoundFault',
                                 'DBSnapshotNotFound', 'DBSnapshotNotFoundFault'})
MAX_DATABASE_ID_LENGTH = 63


@dataclass(frozen=True)
class RestoreNames:
    snapshot_id: str
    instance_id: str


def drill_suffix(stack_name: str) -> str:
    return hashlib.sha256(stack_name.encode('utf-8')).hexdigest()[:8]


def restore_names(database_id: str, stack_name: str) -> RestoreNames:
    def name(ending: str) -> str:
        return database_id[:MAX_DATABASE_ID_LENGTH - len(ending)].rstrip('-') + ending

    suffix = drill_suffix(stack_name)
    return RestoreNames(name(f'-snap-{suffix}'), name(f'-rst-{suffix}'))


def restores_database(stack: dict) -> bool:
    return any(tag.get('Key') == RESTORES_DATABASE_TAG and tag.get('Value') == 'true' for tag in stack.get('Tags') or [])


def _problem(aws: Any, commands: tuple[tuple[str, ...], ...]) -> str | None:
    """Run the commands until one fails. A database or snapshot that is already gone is not a problem."""
    try:
        for command in commands:
            aws('rds', *command)
    except (AwsCommandError, TimeoutError) as error:
        return None if getattr(error, 'error_code', '') in DATABASE_GONE_CODES else str(error)
    return None


def remove_restored_copy(aws: Any, names: RestoreNames) -> list[str]:
    """Delete the restored instance and its snapshot; return what may still exist and why."""
    instance = ('--db-instance-identifier', names.instance_id)
    problems = {
        f'restored database {names.instance_id}': _problem(aws, (
            ('delete-db-instance', *instance, '--skip-final-snapshot', '--delete-automated-backups'),
            ('wait', 'db-instance-deleted', *instance))),
        f'snapshot {names.snapshot_id}': _problem(aws, (
            ('delete-db-snapshot', '--db-snapshot-identifier', names.snapshot_id),)),
    }
    return [f'{copy} may still exist: {problem}' for copy, problem in problems.items() if problem]
