"""Reads that look for what a deleted stack left behind. None of them changes anything.

A read that is refused, throttled or answered in an unexpected shape raises: it never counts as "nothing there".
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
from typing import Any

from aws_listing import read_all
from gate_buckets import answer_unless
from gate_leftovers.kinds import SCHEDULED_KEY_STATES
from gate_stacks import listed_gate_stacks
from launch_stack_observations import ObservationError, require

BUCKET = 'AWS::S3::Bucket'
LOG_GROUP = 'AWS::Logs::LogGroup'
SECRET = 'AWS::SecretsManager::Secret'
SNAPSHOT = 'AWS::RDS::DBSnapshot'
TYPE_BY_ARN = ((':s3:::', BUCKET), (':secretsmanager:', SECRET), (':log-group:', LOG_GROUP), (':snapshot:', SNAPSHOT))
LOGICAL_ID_TAG = 'aws:cloudformation:logical-id'
STACK_ID_TAG = 'aws:cloudformation:stack-id'
GATE_TAGS = ('HonuaGate', 'HonuaGateAttempt', 'HonuaGateOwner')
KEPT = 'kept'
SCHEDULED_FOR_DELETION = 'scheduled for deletion'
KEY_GONE_CODES = frozenset({'NotFoundException'})
SECRET_GONE_CODES = frozenset({'ResourceNotFoundException'})
SNAPSHOT_GONE_CODES = frozenset({'DBSnapshotNotFound', 'DBSnapshotNotFoundFault'})
TAGGED_WITH_STACK_ID = ('s3', 'secretsmanager:secret', 'logs:log-group', 'rds:snapshot')


@dataclass(frozen=True)
class TaggedResource:
    resource_type: str
    physical_id: str
    logical_id: str


@dataclass(frozen=True)
class GateStack:
    name: str
    stack_id: str
    created: dt.datetime | None
    root_id: str | None


def key_state(aws: Any, key_id: str) -> str | None:
    """Whether a KMS key is kept or on its way out; None once it is gone."""
    answer = answer_unless(aws, KEY_GONE_CODES, 'kms', 'describe-key', '--key-id', key_id)
    if answer is None:
        return None
    state = (answer.get('KeyMetadata') or {}).get('KeyState')
    require(bool(state), 'kms describe-key returned no key state')
    return SCHEDULED_FOR_DELETION if state in SCHEDULED_KEY_STATES else KEPT


def secret_state(aws: Any, secret_id: str) -> str | None:
    """Whether a secret is kept or on its way out; None once it is gone."""
    answer = answer_unless(aws, SECRET_GONE_CODES, 'secretsmanager', 'describe-secret', '--secret-id', secret_id)
    if answer is None:
        return None
    require(bool(answer.get('ARN')), 'secretsmanager describe-secret returned no secret')
    return SCHEDULED_FOR_DELETION if answer.get('DeletedDate') else KEPT


def manual_snapshots(aws: Any, instance_id: str) -> list[dict]:
    """Manual and final snapshots of one database instance: the lane role reads no others."""
    return read_all(aws, ('rds', 'describe-db-snapshots', '--snapshot-type', 'manual',
                          '--db-instance-identifier', instance_id), 'DBSnapshots')


def snapshot_names(aws: Any, instance_id: str) -> list[str]:
    """The names of those snapshots, the newest first."""
    created = {item['DBSnapshotIdentifier']: str(item.get('SnapshotCreateTime', ''))
               for item in manual_snapshots(aws, instance_id)}
    return sorted(created, key=created.__getitem__, reverse=True)


def snapshot_exists(aws: Any, snapshot_id: str) -> bool:
    answer = answer_unless(aws, SNAPSHOT_GONE_CODES,
                           'rds', 'describe-db-snapshots', '--db-snapshot-identifier', snapshot_id)
    return answer is not None


def buckets(aws: Any) -> dict[str, dt.datetime | None]:
    """Every bucket of the account with its creation time."""
    return {item['Name']: parse_time(item.get('CreationDate'))
            for item in read_all(aws, ('s3api', 'list-buckets'), 'Buckets')}


def log_groups(aws: Any, prefix: str) -> dict[str, dt.datetime | None]:
    """The log groups whose name starts with the prefix, with their creation time."""
    command = ('logs', 'describe-log-groups', '--log-group-name-prefix', prefix)
    return {item['logGroupName']: parse_time(item.get('creationTime')) for item in read_all(aws, command, 'logGroups')}


def _tagged(aws: Any, tags: dict[str, str], resource_types: tuple[str, ...]) -> list[dict]:
    filters = json.dumps([{'Key': key, 'Values': [value]} for key, value in sorted(tags.items())])
    return read_all(aws, ('resourcegroupstaggingapi', 'get-resources', '--tag-filters', filters,
                          '--resource-type-filters', *resource_types), 'ResourceTagMappingList')


def _identify(arn: str) -> tuple[str, str]:
    """The type and physical id of a tagged resource."""
    for marker, resource_type in TYPE_BY_ARN:
        if marker in arn:
            return resource_type, arn if resource_type == SECRET else arn.split(marker, 1)[1].removesuffix(':*')
    raise ObservationError('one has an unexpected type')


def tagged_with_stack(aws: Any, stack_id: str) -> list[TaggedResource]:
    resources = []
    for item in _tagged(aws, {STACK_ID_TAG: stack_id}, TAGGED_WITH_STACK_ID):
        tags = {tag['Key']: tag['Value'] for tag in item['Tags']}
        resources.append(TaggedResource(*_identify(item['ResourceARN']), tags.get(LOGICAL_ID_TAG, '')))
    return resources


def keys_with_stack_tags(aws: Any, stack: dict) -> list[str]:
    """Ids of the keys that carry the gate's tags of the stack. KMS takes no aws: tag, so a key never names its stack
    id, and the stacks of one run can share these tags. An update can change the stack's other tags."""
    tags = {item['Key']: item['Value'] for item in stack.get('Tags') or [] if item['Key'] in GATE_TAGS}
    require(bool(tags.get('HonuaGateAttempt')), 'the stack carries no tag of its run')
    return [item['ResourceARN'].rsplit('/', 1)[-1] for item in _tagged(aws, tags, ('kms:key',))]


def gate_stacks(aws: Any) -> list[GateStack]:
    """Every gate stack CloudFormation still lists, deleted ones included."""
    return [GateStack(item['StackName'], item['StackId'], parse_time(item.get('CreationTime')), item.get('RootId'))
            for item in listed_gate_stacks(aws)]


def parse_time(value: Any) -> dt.datetime | None:
    """A time as the AWS CLI prints it, or as the milliseconds CloudWatch Logs uses."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc)
    if not isinstance(value, dt.datetime):
        value = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
