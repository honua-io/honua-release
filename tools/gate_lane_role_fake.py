"""What the gate lane role may ask AWS by name, so that a fake account refuses calls the real one would refuse.

An allow on gate-named resources does not cover a call that names no resource: AWS checks such a call against
every resource. An operation missing here is refused; add it only when the role's policy allows it. Of the conditions
on tags two are modelled: a stack is created or updated with the gate tag in the request itself, and the secrets of
other stacks are not described.
"""
from __future__ import annotations

from collections.abc import Callable
import re
from typing import Any

from gate_stacks import GATE_PREFIX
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
# Generated secret names and key ids carry no stack name, so these metadata reads are allowed on all of them.
ANY_NAME_RE = re.compile(r'.')
STACK_NAME_TAG = 'aws:cloudformation:stack-name'
CALLBACK_FUNCTION_RE = re.compile(r'^honua-gate-reaper-callbacks$')

STACK_OPERATIONS = (
    'create-stack', 'update-stack', 'delete-stack', 'continue-update-rollback', 'wait', 'describe-stacks',
    'describe-stack-events', 'describe-stack-resource', 'list-stack-resources', 'get-template',
    'update-termination-protection')
# These must pass the CloudFormation service role themselves; the CLI adapter adds it to updates and deletions.
NEEDS_SERVICE_ROLE = ('create-stack', 'continue-update-rollback', 'create-change-set')
NEEDS_GATE_TAG = ('create-stack', 'update-stack')
GATE_TAG_RE = re.compile(r'Key=HonuaGate,Value=true|"Key": "HonuaGate", "Value": "true"')
UNSCOPED = {('cloudformation', 'list-stacks'), ('logs', 'describe-log-groups'), ('sts', 'get-caller-identity'),
            ('cloudformation', 'get-template-summary'),
            ('s3api', 'list-buckets'), ('resourcegroupstaggingapi', 'get-resources')}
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
        'describe-log-streams', 'filter-log-events', 'get-log-events')},
    ('secretsmanager', 'get-secret-value'): {'--secret-id': GATE_SECRET_RE},
    **{('s3api', operation): {'--bucket': GATE_TEMPLATE_BUCKET_RE, '--key': re.compile(r'^templates/')}
       for operation in ('get-object', 'put-object')},
    ('secretsmanager', 'describe-secret'): {'--secret-id': ANY_NAME_RE},
    ('kms', 'describe-key'): {'--key-id': ANY_NAME_RE},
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


def _is_foreign_secret(command: tuple[str, ...], answer: Any) -> bool:
    if command[:2] != ('secretsmanager', 'describe-secret'):
        return False
    owners = [tag['Value'] for tag in answer.get('Tags') or [] if tag['Key'] == STACK_NAME_TAG]
    return any(not owner.startswith(GATE_PREFIX) for owner in owners)


def as_gate_lane(aws: Callable[..., Any]) -> Callable[..., Any]:
    """The fake account as the lane role sees it."""
    def call(*command: str) -> Any:
        refusal = AwsCommandError(f'aws {command[0]} {command[1]} failed (AccessDenied)', 'AccessDenied')
        if not allows(command):
            raise refusal
        answer = aws(*command)
        if _is_foreign_secret(command, answer):
            raise refusal
        return answer
    return call
