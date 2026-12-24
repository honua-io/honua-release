"""What a deleted stack left in the account, found by looking. Nothing here deletes or changes anything.

Three searches cover what each of the others cannot see: the stack's own resource list, tags, and names. A final
database snapshot and the log groups AWS services make are on no resource list; a resource an update replaced is
only tagged; a resource made outside CloudFormation has only its name.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from cfn_template import TemplateError, parse_template_body
from gate_stacks import listed_gate_stacks
from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError, require, resource_summaries
from leftover_reads import (
    KEPT, SCHEDULED_FOR_DELETION, buckets, key_state, keys_with_stack_tags, log_groups, manual_snapshots, parse_time,
    secret_state, snapshot_exists, tagged_with_stack,
)
from native_ecs_attempt import RetryableStackRead

BUCKET = 'AWS::S3::Bucket'
CLUSTER = 'AWS::ECS::Cluster'
DATABASE = 'AWS::RDS::DBInstance'
KEY = 'AWS::KMS::Key'
LOG_GROUP = 'AWS::Logs::LogGroup'
NESTED_STACK = 'AWS::CloudFormation::Stack'
SECRET = 'AWS::SecretsManager::Secret'
SNAPSHOT = 'AWS::RDS::DBSnapshot'
DELETED = 'DELETE_COMPLETE'
SKIPPED = 'DELETE_SKIPPED'
RETAINED_POLICIES = frozenset({'Retain', 'RetainExceptOnCreate'})
LOGICAL_ID_TAG = 'aws:cloudformation:logical-id'
PRE_UPGRADE_SNAPSHOT_MAKER = 'PreUpgradeSnapshot'
DATABASE_LOGS = '/aws/rds/instance/'
INSIGHTS_LOGS = '/aws/ecs/containerinsights/'
LOG_GROUP_PREFIXES = ('/honua/', '/aws/vendedlogs/honua/', 'aws-waf-logs-', '/aws/lambda/', DATABASE_LOGS, INSIGHTS_LOGS)
READ_ERRORS = (AwsCommandError, RetryableStackRead, ConnectionError, TimeoutError, ValueError)
BACKUP_VAULT = 'AWS::Backup::BackupVault'
BACKUP_SNAPSHOT_PREFIX = 'awsbackup:'
AUTOMATED_SNAPSHOT_PREFIX = 'rds:'
STATE_READERS = {KEY: key_state, SECRET: secret_state}
TYPE_BY_ARN = ((':s3:::', BUCKET), (':secretsmanager:', SECRET), (':log-group:', LOG_GROUP), (':snapshot:', SNAPSHOT))


class UnreadableLeftovers(ObservationError):
    """Something could not be read, so what the stack left is unknown."""


@dataclass(frozen=True)
class DeletedStack:
    stack_id: str
    resources: list[dict]
    template: dict

    @property
    def name(self) -> str:
        return self.stack_id.split('/')[1]

    def of_type(self, resource_type: str) -> list[dict]:
        return [item for item in self.resources
                if item.get('ResourceType') == resource_type and item.get('PhysicalResourceId')]

    def kept(self, resource_type: str) -> bool:
        return any(item.get('ResourceStatus') == SKIPPED for item in self.of_type(resource_type))

    def definition(self, logical_id: str) -> dict:
        definition = self.template.get(logical_id)
        return definition if isinstance(definition, dict) else {}

    def setting(self, logical_id: str, name: str) -> list:
        """A list property the template states literally; an intrinsic counts as not stated."""
        value = (self.definition(logical_id).get('Properties') or {}).get(name)
        return value if isinstance(value, list) else []


@dataclass(frozen=True)
class Leftover:
    """`accepted` says that the template documents it. `name` identifies what no stack resource list can."""
    resource_type: str
    logical_id: str
    accepted: bool
    state: str = KEPT
    name: str = ''

    def as_dict(self) -> dict:
        named = {'name': self.name} if self.name else {}
        return {'type': self.resource_type, 'logicalId': self.logical_id or None, **named,
                'state': self.state, 'accepted': self.accepted}


def template_resources(aws: Any, stack_id: str) -> dict:
    body = aws('cloudformation', 'get-template', '--stack-name', stack_id).get('TemplateBody')
    try:
        return parse_template_body(body, 'The deleted stack template is unreadable')['Resources']
    except TemplateError as error:
        raise ObservationError(str(error)) from None


def deleted_stack_tree(aws: Any, stack_id: str) -> list[DeletedStack]:
    """A deleted stack and its nested stacks."""
    stack = DeletedStack(stack_id, resource_summaries(aws, stack_id), template_resources(aws, stack_id))
    nested = [part for item in stack.of_type(NESTED_STACK) for part in deleted_stack_tree(aws, item['PhysicalResourceId'])]
    return [stack, *nested]


def _belongs(stem: str, stack_name: str) -> bool:
    stem, stack_name = stem.lower(), stack_name.lower()
    return stem == stack_name or stem.startswith((f'{stack_name}-', f'{stack_name}/'))


def names_stack(stem: str, stack_name: str, gate_stack_names: Iterable[str]) -> bool:
    """Whether a generated name starts with this stack's name, and not with a longer one that contains it."""
    return _belongs(stem, stack_name) and not any(
        len(other) > len(stack_name) and _belongs(stem, other) for other in gate_stack_names)


def _identify(arn: str) -> tuple[str, str]:
    """The type and physical id of a tagged resource."""
    for marker, resource_type in TYPE_BY_ARN:
        if marker in arn:
            return resource_type, arn if resource_type == SECRET else arn.split(marker, 1)[1].removesuffix(':*')
    raise ObservationError('a tagged resource has an unexpected type')


def _service_log_groups(stack: DeletedStack) -> dict[str, str]:
    """Log groups AWS makes for features the template switches on, and the resource each belongs to."""
    groups = {}
    for item in stack.of_type(DATABASE):
        for log in stack.setting(item['LogicalResourceId'], 'EnableCloudwatchLogsExports'):
            groups[f"{DATABASE_LOGS}{item['PhysicalResourceId']}/{log}"] = item['LogicalResourceId']
    for item in stack.of_type(CLUSTER):
        settings = stack.setting(item['LogicalResourceId'], 'ClusterSettings')
        if any(setting.get('Name') == 'containerInsights' and setting.get('Value') in ('enabled', 'enhanced')
               for setting in settings if isinstance(setting, dict)):
            groups[f"{INSIGHTS_LOGS}{item['PhysicalResourceId']}/performance"] = item['LogicalResourceId']
    return groups


class _Search:
    def __init__(self, aws: Any, stack: dict) -> None:
        self._aws = aws
        self._stack = stack
        self._created = parse_time(stack.get('CreationTime'))
        self._found: dict[tuple[str, str], Leftover] = {}
        self._unread: list[str] = []
        self._examined: set[str] = set()
        self._bucket_times: dict[str, Any] = {}

    def run(self) -> list[Leftover]:
        tree = self._read('the resource list and template', deleted_stack_tree, self._stack['StackId'], missing=[])
        if tree:
            self._bucket_times = self._read('buckets', buckets, missing={})
            for stack in tree:
                self._listed_resources(stack)
                self._snapshots(stack)
                self._tagged_resources(stack)
            self._tagged_keys()
            self._named_resources(tree)
        if self._unread:
            raise UnreadableLeftovers('what the stack left could not be read: ' + '; '.join(self._unread))
        return sorted(self._found.values(), key=lambda item: (item.resource_type, item.logical_id, item.name))

    def _read(self, subject: str, read: Callable[..., Any], *args: Any, missing: Any = None) -> Any:
        try:
            return read(self._aws, *args)
        except READ_ERRORS as error:
            self._unread.append(f'{subject} ({error})')
            return missing

    def _add(self, physical_id: str, leftover: Leftover) -> None:
        self._found.setdefault((leftover.resource_type, physical_id), leftover)

    def _listed_resources(self, stack: DeletedStack) -> None:
        for item in stack.resources:
            resource_type, logical_id = item.get('ResourceType', ''), item['LogicalResourceId']
            physical_id, status = item.get('PhysicalResourceId'), item.get('ResourceStatus')
            state = KEPT if status != DELETED else None
            if physical_id and resource_type in STATE_READERS:
                self._examined.add(physical_id)
                state = self._read(f'{resource_type} {logical_id}', STATE_READERS[resource_type], physical_id)
            if state is None:
                continue
            retained = status == SKIPPED and stack.definition(logical_id).get('DeletionPolicy') in RETAINED_POLICIES
            leaving_with_stack = status == DELETED and state == SCHEDULED_FOR_DELETION
            self._add(physical_id or logical_id,
                      Leftover(resource_type, logical_id, retained or leaving_with_stack, state))

    def _snapshots(self, stack: DeletedStack) -> None:
        """The newest snapshot is the final one the Snapshot policy asks for; the others need a reason of their own."""
        for item in stack.of_type(DATABASE):
            logical_id, instance = item['LogicalResourceId'], item['PhysicalResourceId']
            pre_upgrade_prefix = f'{instance}-pre-upgrade-'
            final_expected = stack.definition(logical_id).get('DeletionPolicy') == 'Snapshot'
            snapshots = self._read(f'snapshots of {logical_id}', manual_snapshots, instance, missing=[])
            for snapshot in sorted(snapshots, key=lambda entry: str(entry.get('SnapshotCreateTime', '')), reverse=True):
                name = snapshot['DBSnapshotIdentifier']
                if name.startswith(pre_upgrade_prefix):
                    accepted = PRE_UPGRADE_SNAPSHOT_MAKER in stack.template
                else:
                    accepted, final_expected = final_expected, False
                self._add(name, Leftover(SNAPSHOT, logical_id, accepted, name=name))

    def _tagged_resources(self, stack: DeletedStack) -> None:
        current = {item.get('PhysicalResourceId') for item in stack.resources}
        for item in self._read('resources tagged with the stack id', tagged_with_stack, stack.stack_id, missing=[]):
            tags = {tag['Key']: tag['Value'] for tag in item.get('Tags') or []}
            resource_type, physical_id = _identify(item['ResourceARN'])
            state = None if physical_id in self._examined else self._read(
                f'{resource_type} {tags.get(LOGICAL_ID_TAG, "")}'.strip(), self._state, resource_type, physical_id)
            if state is None:
                continue
            logical_id = tags.get(LOGICAL_ID_TAG, '')
            replaced = (physical_id not in current
                        and stack.definition(logical_id).get('UpdateReplacePolicy') in RETAINED_POLICIES)
            in_kept_vault = physical_id.startswith(BACKUP_SNAPSHOT_PREFIX) and stack.kept(BACKUP_VAULT)
            self._add(physical_id, Leftover(resource_type, logical_id, replaced or in_kept_vault, state,
                                            '' if physical_id in current else physical_id.rsplit(':', 1)[-1]))

    def _state(self, aws: Any, resource_type: str, physical_id: str) -> str | None:
        """The tag index still lists a resource for a while after it is gone, so each one is looked up."""
        if resource_type in STATE_READERS:
            return STATE_READERS[resource_type](aws, physical_id)
        if resource_type == BUCKET:
            return KEPT if physical_id in self._bucket_times else None
        if resource_type == SNAPSHOT:
            return self._snapshot_state(aws, physical_id)
        return KEPT if physical_id in log_groups(aws, physical_id) else None

    @staticmethod
    def _snapshot_state(aws: Any, snapshot_id: str) -> str | None:
        """RDS removes automated snapshots with their instance. AWS Backup owns its own, which the lane cannot look up."""
        if snapshot_id.startswith(AUTOMATED_SNAPSHOT_PREFIX):
            return None
        return KEPT if snapshot_id.startswith(BACKUP_SNAPSHOT_PREFIX) or snapshot_exists(aws, snapshot_id) else None

    def _tagged_keys(self) -> None:
        for key_id in self._read('keys tagged as the stack', keys_with_stack_tags, self._stack, missing=[]):
            state = None if key_id in self._examined else self._read('a key tagged as the stack', key_state, key_id)
            if state is not None:
                self._add(key_id, Leftover(KEY, '', False, state, key_id))

    def _named_resources(self, tree: list[DeletedStack]) -> None:
        listed = self._read('gate stack names', listed_gate_stacks, missing=[])
        names = {stack['StackName'] for stack in listed}
        logical_ids = {item.get('PhysicalResourceId'): item['LogicalResourceId'] for stack in tree for item in stack.resources}
        for stack in tree:
            for name, created in self._bucket_times.items():
                if names_stack(name, stack.name, names) and self._is_new(created):
                    self._add(name, Leftover(BUCKET, logical_ids.get(name, ''), False, name=name))
            documented = _service_log_groups(stack)
            for name in self._log_group_names(stack, names):
                logical_id = documented.get(name) or logical_ids.get(name, '')
                self._add(name, Leftover(LOG_GROUP, logical_id, name in documented, name=name))

    def _log_group_names(self, stack: DeletedStack, gate_stack_names: set[str]) -> set[str]:
        own = set()
        for service in LOG_GROUP_PREFIXES:
            groups = self._read(f'log groups {service}', log_groups, f'{service}{stack.name}', missing={})
            own |= {name for name, created in groups.items() if self._is_new(created)
                    and names_stack(name.removeprefix(service), stack.name, gate_stack_names)}
        for service, resource_type in ((DATABASE_LOGS, DATABASE), (INSIGHTS_LOGS, CLUSTER)):
            for item in stack.of_type(resource_type):
                own |= set(self._read(f"log groups of {item['LogicalResourceId']}", log_groups,
                                      f"{service}{item['PhysicalResourceId']}/", missing={}))
        return own

    def _is_new(self, created: Any) -> bool:
        """An older resource belongs to an earlier stack; one without a time is not ruled out."""
        return created is None or self._created is None or created >= self._created


def remaining_resources(aws: Any, stack: dict) -> list[dict]:
    """What is left of a deleted stack, as describe-stacks gives it by id. Raises when anything could not be read."""
    return [leftover.as_dict() for leftover in _Search(aws, stack).run()]


def describe_leftover(entry: dict) -> str:
    return ' '.join(filter(None, (entry['type'], entry['logicalId'], entry.get('name'), f"({entry['state']})")))


def undocumented(remaining: Iterable[dict]) -> list[str]:
    return [describe_leftover(entry) for entry in remaining if entry['accepted'] is not True]


def require_documented(remaining: Any) -> None:
    """Accept only what the deleted stack's template documents as kept."""
    require(isinstance(remaining, list), 'What the stack left was not looked up')
    unexpected = undocumented(remaining)
    require(not unexpected, 'Stack resource deletion was not confirmed: its template does not document that it keeps '
            + ', '.join(unexpected))
