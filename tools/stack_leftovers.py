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
from gate_stacks import DELETED
from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError, require, resource_summaries
from leftover_reads import (
    BUCKET, KEPT, LOG_GROUP, SCHEDULED_FOR_DELETION, SECRET, SNAPSHOT, GateStack, buckets, gate_stacks, key_state,
    keys_with_stack_tags, log_groups, parse_time, secret_state, snapshot_exists, snapshot_names, tagged_with_stack,
)
from native_ecs_attempt import RetryableStackRead

CLUSTER = 'AWS::ECS::Cluster'
DATABASE = 'AWS::RDS::DBInstance'
KEY = 'AWS::KMS::Key'
NESTED_STACK = 'AWS::CloudFormation::Stack'
SKIPPED = 'DELETE_SKIPPED'
RETAINED_POLICIES = frozenset({'Retain', 'RetainExceptOnCreate'})
FINAL_SNAPSHOT_POLICY = 'Snapshot'
PRE_UPGRADE_SNAPSHOT_MAKER = 'PreUpgradeSnapshot'
DATABASE_LOGS = '/aws/rds/instance/'
INSIGHTS_LOGS = '/aws/ecs/containerinsights/'
LOG_GROUP_PREFIXES = ('/honua/', '/aws/vendedlogs/honua/', 'aws-waf-logs-', '/aws/lambda/', DATABASE_LOGS, INSIGHTS_LOGS)
READ_ERRORS = (AwsCommandError, RetryableStackRead, ConnectionError, TimeoutError, ValueError,
               KeyError, TypeError, AttributeError)
BACKUP_VAULT = 'AWS::Backup::BackupVault'
BACKUP_SNAPSHOT_PREFIX = 'awsbackup:'
AUTOMATED_SNAPSHOT_PREFIX = 'rds:'
STATE_READERS = {KEY: key_state, SECRET: secret_state}
LOOKED_UP_TYPES = frozenset({*STATE_READERS, BUCKET, LOG_GROUP})


class UnreadableLeftovers(ObservationError):
    """Something could not be read, so what the stack left is unknown."""


class UndocumentedLeftovers(ObservationError):
    """The stack left something its template does not document as kept; `remaining` lists everything it left."""

    def __init__(self, message: str, remaining: list[dict]) -> None:
        super().__init__(message)
        self.remaining = remaining


@dataclass(frozen=True)
class ListedStack:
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


def deleted_stack_tree(aws: Any, stack_id: str) -> list[ListedStack]:
    """A deleted stack and its nested stacks."""
    resources = resource_summaries(aws, stack_id)
    require(all(item.get('LogicalResourceId') and item.get('ResourceStatus') for item in resources),
            'a listed resource has no logical id or status')
    stack = ListedStack(stack_id, resources, template_resources(aws, stack_id))
    nested = [part for item in stack.of_type(NESTED_STACK) for part in deleted_stack_tree(aws, item['PhysicalResourceId'])]
    return [stack, *nested]


def _belongs(stem: str, stack_name: str) -> bool:
    stem, stack_name = stem.lower(), stack_name.lower()
    return stem == stack_name or stem.startswith((f'{stack_name}-', f'{stack_name}/'))


def names_stack(stem: str, stack_name: str, gate_stack_names: Iterable[str]) -> bool:
    """Whether a generated name starts with this stack's name, and not with a longer one that contains it."""
    return _belongs(stem, stack_name) and not any(
        len(other) > len(stack_name) and _belongs(stem, other) for other in gate_stack_names)


def _service_log_groups(stack: ListedStack) -> dict[str, str]:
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
    def __init__(self, aws: Any, stack: dict, removed: frozenset[str]) -> None:
        self._aws = aws
        self._stack = stack
        self._created = parse_time(stack.get('CreationTime'))
        self._found: dict[tuple[str, str], Leftover] = {}
        self._unread: list[str] = []
        self._removed = removed
        self._bucket_times: dict[str, Any] = {}
        self._gate_stacks: list[GateStack] = []
        self._gate_stack_names: set[str] = set()
        self._replaced: Any = None
        self._listed_ids: dict[str, set] = {}

    def run(self) -> list[Leftover]:
        self._learn_other_stacks()
        tree = self._own_stacks()
        if tree:
            self._bucket_times = self._read('buckets', buckets, missing={})
            for stack in tree:
                self._listed_resources(stack)
                self._snapshots(stack)
                self._tagged_resources(stack)
            self._tagged_keys({stack.stack_id for stack in tree})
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
        if physical_id not in self._removed:
            self._found.setdefault((leftover.resource_type, physical_id), leftover)

    def _learn_other_stacks(self) -> None:
        self._gate_stacks = self._read('gate stack names', gate_stacks, missing=[])
        own_name = self._stack['StackId'].split('/')[1]
        self._gate_stack_names = {stack.name for stack in self._gate_stacks}
        self._replaced = min((stack.created for stack in self._gate_stacks if stack.created and self._created
                              and stack.name == own_name and stack.created > self._created), default=None)

    def _own_stacks(self) -> list[ListedStack]:
        """The stack, its nested stacks, and those an earlier update removed, which only their root id still ties to it."""
        root_id = self._stack['StackId']
        own: dict[str, ListedStack] = {}
        for stack_id in (root_id, *(stack.stack_id for stack in self._gate_stacks if stack.root_id == root_id)):
            if stack_id not in own:
                tree = self._read('the resource list and template', deleted_stack_tree, stack_id, missing=[])
                own.update((stack.stack_id, stack) for stack in tree)
        return list(own.values())

    def _listed_resources(self, stack: ListedStack) -> None:
        for item in stack.resources:
            resource_type, logical_id = item.get('ResourceType', ''), item['LogicalResourceId']
            physical_id, status = item.get('PhysicalResourceId'), item.get('ResourceStatus')
            state = KEPT if status != DELETED else None
            if physical_id and resource_type in LOOKED_UP_TYPES:
                state = self._read(f'{resource_type} {logical_id}', self._state, resource_type, physical_id)
            if state is None:
                continue
            retained = status == SKIPPED and stack.definition(logical_id).get('DeletionPolicy') in RETAINED_POLICIES
            leaving_with_stack = status == DELETED and state == SCHEDULED_FOR_DELETION
            self._add(physical_id or logical_id,
                      Leftover(resource_type, logical_id, retained or leaving_with_stack, state))

    def _snapshots(self, stack: ListedStack) -> None:
        """The newest snapshot is the final one the Snapshot policy asks for; the others need a reason of their own."""
        for item in stack.of_type(DATABASE):
            logical_id, instance = item['LogicalResourceId'], item['PhysicalResourceId']
            pre_upgrade_prefix = f'{instance}-pre-upgrade-'
            final_expected = stack.definition(logical_id).get('DeletionPolicy') == FINAL_SNAPSHOT_POLICY
            for name in self._read(f'snapshots of {logical_id}', snapshot_names, instance, missing=[]):
                if name.startswith(pre_upgrade_prefix):
                    accepted = PRE_UPGRADE_SNAPSHOT_MAKER in stack.template
                else:
                    accepted, final_expected = final_expected, False
                self._add(name, Leftover(SNAPSHOT, logical_id, accepted, name=name))

    def _tagged_resources(self, stack: ListedStack) -> None:
        """The stack's list names only its current resources, so what it does not name was replaced by an update."""
        current = {item.get('PhysicalResourceId') for item in stack.resources}
        for item in self._read('resources tagged with the stack id', tagged_with_stack, stack.stack_id, missing=[]):
            state = None if item.physical_id in current else self._read(
                f'{item.resource_type} {item.logical_id}'.strip(), self._state, item.resource_type, item.physical_id)
            if state is None:
                continue
            policy = stack.definition(item.logical_id).get('UpdateReplacePolicy')
            documented = policy in RETAINED_POLICIES or state == SCHEDULED_FOR_DELETION
            if item.resource_type == SNAPSHOT:
                in_kept_vault = item.physical_id.startswith(BACKUP_SNAPSHOT_PREFIX) and stack.kept(BACKUP_VAULT)
                documented = policy == FINAL_SNAPSHOT_POLICY or in_kept_vault
            self._add(item.physical_id, Leftover(item.resource_type, item.logical_id, documented, state,
                                                 item.physical_id.rsplit(':', 1)[-1]))

    def _state(self, aws: Any, resource_type: str, physical_id: str) -> str | None:
        """The tag index still lists a resource for a while after it is gone, so each one is looked up."""
        if resource_type in STATE_READERS:
            return STATE_READERS[resource_type](aws, physical_id)
        if resource_type == BUCKET:
            return KEPT if physical_id in self._bucket_times else None
        if resource_type == SNAPSHOT:
            return self._snapshot_state(aws, physical_id)
        groups = log_groups(aws, physical_id)
        return KEPT if physical_id in groups and self._from_its_time(groups[physical_id]) else None

    @staticmethod
    def _snapshot_state(aws: Any, snapshot_id: str) -> str | None:
        """RDS removes automated snapshots with their instance. AWS Backup owns its own, which the lane cannot look up."""
        if snapshot_id.startswith(AUTOMATED_SNAPSHOT_PREFIX):
            return None
        return KEPT if snapshot_id.startswith(BACKUP_SNAPSHOT_PREFIX) or snapshot_exists(aws, snapshot_id) else None

    def _tagged_keys(self, own_ids: set[str]) -> None:
        for key_id in self._read('keys tagged as the stack', keys_with_stack_tags, self._stack, missing=[]):
            state = self._read('a key tagged as the stack', key_state, key_id)
            if state is not None and (KEY, key_id) not in self._found and not self._is_listed_elsewhere(key_id, own_ids):
                self._add(key_id, Leftover(KEY, '', state == SCHEDULED_FOR_DELETION, state, key_id))

    def _is_listed_elsewhere(self, physical_id: str, own_ids: set[str]) -> bool:
        """Whether another gate stack lists the resource. The stacks made closest in time are asked first."""
        def distance(stack: GateStack) -> float:
            known = stack.created and self._created
            return abs((stack.created - self._created).total_seconds()) if known else float('inf')

        return any(physical_id in self._physical_ids(stack)
                   for stack in sorted(self._gate_stacks, key=distance) if stack.stack_id not in own_ids)

    def _physical_ids(self, stack: GateStack) -> set:
        if stack.stack_id not in self._listed_ids:
            resources = self._read(f'the resources of {stack.name}', resource_summaries, stack.stack_id, missing=[])
            self._listed_ids[stack.stack_id] = {item.get('PhysicalResourceId') for item in resources}
        return self._listed_ids[stack.stack_id]

    def _named_resources(self, tree: list[ListedStack]) -> None:
        logical_ids = {item.get('PhysicalResourceId'): item['LogicalResourceId'] for stack in tree for item in stack.resources}
        for stack in tree:
            for name, created in self._bucket_times.items():
                if names_stack(name, stack.name, self._gate_stack_names) and self._from_its_time(created):
                    self._add(name, Leftover(BUCKET, logical_ids.get(name, ''), False, name=name))
            documented = _service_log_groups(stack)
            for name in self._log_group_names(stack):
                logical_id = documented.get(name) or logical_ids.get(name, '')
                self._add(name, Leftover(LOG_GROUP, logical_id, name in documented, name=name))

    def _log_group_names(self, stack: ListedStack) -> set[str]:
        own = set()
        for service in LOG_GROUP_PREFIXES:
            groups = self._read(f'log groups {service}', log_groups, f'{service}{stack.name}', missing={})
            own |= {name for name, created in groups.items() if self._from_its_time(created)
                    and names_stack(name.removeprefix(service), stack.name, self._gate_stack_names)}
        for service, resource_type in ((DATABASE_LOGS, DATABASE), (INSIGHTS_LOGS, CLUSTER)):
            for item in stack.of_type(resource_type):
                own |= set(self._read(f"log groups of {item['LogicalResourceId']}", log_groups,
                                      f"{service}{item['PhysicalResourceId']}/", missing={}))
        return own

    def _from_its_time(self, created: Any) -> bool:
        """Whether a name can be this stack's: an earlier or later stack may have had the same one."""
        if created is None or self._created is None:
            return True
        return created >= self._created and (self._replaced is None or created < self._replaced)


def remaining_resources(aws: Any, stack: dict, removed: Iterable[str] = ()) -> list[dict]:
    """What is left of a deleted stack, as describe-stacks gives it by id. Raises when anything could not be read.

    `removed` holds the physical ids of resources the caller has deleted since.
    """
    return [leftover.as_dict() for leftover in _Search(aws, stack, frozenset(removed)).run()]


def describe_leftover(entry: dict) -> str:
    return ' '.join(filter(None, (entry['type'], entry['logicalId'], entry.get('name'), f"({entry['state']})")))


def undocumented(remaining: Iterable[dict]) -> list[str]:
    return [describe_leftover(entry) for entry in remaining if entry['accepted'] is not True]


def require_documented(remaining: Any) -> None:
    """Accept only what the deleted stack's template documents as kept."""
    require(isinstance(remaining, list), 'What the stack left was not looked up')
    unexpected = undocumented(remaining)
    if unexpected:
        raise UndocumentedLeftovers('Stack resource deletion was not confirmed: its template does not document that it '
                                    'keeps ' + ', '.join(unexpected), remaining)
