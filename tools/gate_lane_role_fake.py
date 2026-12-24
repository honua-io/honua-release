"""What the gate lane role may ask AWS by name, so that a fake account refuses calls the real one would refuse.

An allow on gate-named resources does not cover a call that names no resource: AWS checks such a call against
every resource. An operation missing here is refused; add it only when the role's policy allows it. Of the conditions
on tags only one is modelled: a stack is created or updated with the gate tag in the request itself.
"""
from __future__ import annotations

from collections.abc import Callable
import re
from typing import Any

from launch_stack_aws import AwsCommandError

GATE_STACK_RE = re.compile(r'^(arn:aws:cloudformation:us-east-1:[0-9]{12}:stack/)?honua-gate-')
GATE_DATABASE_RE = re.compile(r'^honua-gate-')
DRILL_SNAPSHOT_RE = re.compile(r'^honua-gate-.*-snap-.{8}$')
DRILL_DATABASE_RE = re.compile(r'^honua-gate-.*-rst-.{8}$')
DRILL_CHANGE_SET_RE = re.compile(r'^(upgrade|rollback)-.{8}$')
GATE_TEMPLATE_BUCKET_RE = re.compile(r'^honua-gate-templates-')
GATE_CLUSTER_RE = re.compile(r'^honua-gate-.*-Cluster-')
GATE_LOG_GROUP_RE = re.compile(r'^/honua/honua-gate-')
GATE_SECRET_RE = re.compile(r'^honua-gate/idp/(admin|viewer)$')
CALLBACK_FUNCTION_RE = re.compile(r'^honua-gate-reaper-callbacks$')

STACK_OPERATIONS = (
    'create-stack', 'update-stack', 'delete-stack', 'continue-update-rollback', 'wait', 'describe-stacks',
    'describe-stack-events', 'describe-stack-resource', 'list-stack-resources', 'get-template')
# These must pass the CloudFormation service role themselves; the CLI adapter adds it to updates and deletions.
NEEDS_SERVICE_ROLE = ('create-stack', 'continue-update-rollback', 'create-change-set')
NEEDS_GATE_TAG = ('create-stack', 'update-stack')
GATE_TAG_RE = re.compile(r'Key=HonuaGate,Value=true|"Key": "HonuaGate", "Value": "true"')
UNSCOPED = {('cloudformation', 'list-stacks'), ('logs', 'describe-log-groups'), ('sts', 'get-caller-identity')}
# The options that can name the resource each operation is allowed on, with the names the policy matches.
SCOPED = {
    **{('cloudformation', operation): {'--stack-name': GATE_STACK_RE} for operation in STACK_OPERATIONS},
    **{('cloudformation', operation): {'--stack-name': GATE_STACK_RE, '--change-set-name': DRILL_CHANGE_SET_RE}
       for operation in ('create-change-set', 'describe-change-set', 'execute-change-set')},
    ('rds', 'describe-db-instances'): {'--db-instance-identifier': GATE_DATABASE_RE},
    ('rds', 'wait'): {'--db-instance-identifier': GATE_DATABASE_RE, '--db-snapshot-identifier': GATE_DATABASE_RE},
    ('rds', 'create-db-snapshot'): {
        '--db-instance-identifier': GATE_DATABASE_RE, '--db-snapshot-identifier': DRILL_SNAPSHOT_RE},
    ('rds', 'delete-db-snapshot'): {'--db-snapshot-identifier': DRILL_SNAPSHOT_RE},
    ('rds', 'delete-db-instance'): {'--db-instance-identifier': DRILL_DATABASE_RE},
    ('rds', 'describe-db-snapshots'): {
        '--db-instance-identifier': GATE_DATABASE_RE, '--db-snapshot-identifier': GATE_DATABASE_RE},
    **{('ecs', operation): {'--cluster': GATE_CLUSTER_RE} for operation in (
        'describe-services', 'describe-tasks', 'list-tasks')},
    **{('logs', operation): {'--log-group-name': GATE_LOG_GROUP_RE} for operation in (
        'describe-log-streams', 'get-log-events')},
    ('secretsmanager', 'get-secret-value'): {'--secret-id': GATE_SECRET_RE},
    ('s3api', 'put-object'): {'--bucket': GATE_TEMPLATE_BUCKET_RE, '--key': re.compile(r'^templates/')},
    ('lambda', 'invoke'): {'--function-name': CALLBACK_FUNCTION_RE},
}


def allows(command: tuple[str, ...]) -> bool:
    operation = command[:2]
    if operation in UNSCOPED:
        return True
    if command[1] in NEEDS_SERVICE_ROLE and '--role-arn' not in command:
        return False
    if command[1] in NEEDS_GATE_TAG and not any(GATE_TAG_RE.search(argument) for argument in command):
        return False
    named = [(pattern, command[command.index(option) + 1])
             for option, pattern in SCOPED.get(operation, {}).items() if option in command]
    return bool(named) and all(pattern.match(value) for pattern, value in named)


def as_gate_lane(aws: Callable[..., Any]) -> Callable[..., Any]:
    """The fake account as the lane role sees it."""
    def call(*command: str) -> Any:
        if not allows(command):
            raise AwsCommandError(f'aws {command[0]} {command[1]} failed (AccessDenied)', 'AccessDenied')
        return aws(*command)
    return call
