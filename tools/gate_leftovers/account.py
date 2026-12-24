"""One reading of the gate account: its stacks, what live stacks refer to, and what exists."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import datetime as dt
from functools import cached_property
import json
from typing import Any, Callable, Iterable

from gate_stacks import DELETED, listed_stacks
from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError
from native_ecs_attempt import RetryableStackRead

READ_ERRORS = (AwsCommandError, RetryableStackRead, TimeoutError, KeyError, ValueError)
PARALLEL_READS = 8
MASKED = '****'
# Hidden inputs of the install's side templates that are plain tokens, never the name of a resource.
HIDDEN_TOKENS = frozenset({'ExternalId', 'WatchdogProbeToken'})
CONTINUATION_KEYS = ('NextToken', 'nextToken', 'NextMarker', 'Marker')


def in_parallel(read: Callable[[Any], Any], items: Iterable[Any]) -> list:
    with ThreadPoolExecutor(PARALLEL_READS) as pool:
        return list(pool.map(read, items))


def describe_error(error: BaseException) -> str:
    """The failed call and its code only: the rest of the message can name a resource."""
    if isinstance(error, (AwsCommandError, RetryableStackRead, TimeoutError)):
        return str(error).split(':', 1)[0]
    if isinstance(error, ObservationError):
        return str(error)
    return f'unexpected answer ({type(error).__name__})'


@dataclass(frozen=True)
class Recorded:
    """One resource as the resource list of a deleted stack records it."""

    stack: dict
    logical_id: str
    status: str


@dataclass
class Account:
    aws: Any
    # Resource lists of deleted stacks by stack id. They no longer change, so later readings share them.
    history: dict[str, list[dict]] = field(default_factory=dict)
    now: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))
    _points: dict[str, list[dict]] = field(default_factory=dict, init=False)
    _described: dict[str, dict] = field(default_factory=dict, init=False)

    def rows(self, key: str, *command: str) -> list[dict]:
        """A complete listing; one that says there is more is refused, because a missing row could be a user."""
        page = self.aws(*command)
        if any(page.get(marker) for marker in CONTINUATION_KEYS):
            raise ObservationError(f'{command[0]} {command[1]} answered with an incomplete list')
        return page.get(key) or []

    @cached_property
    def stacks(self) -> list[dict]:
        return listed_stacks(self.aws)

    @cached_property
    def live_stacks(self) -> list[dict]:
        return [stack for stack in self.stacks if stack['StackStatus'] != DELETED]

    @cached_property
    def deleted_stacks(self) -> dict[str, dict]:
        return {stack['StackId']: stack for stack in self.stacks if stack['StackStatus'] == DELETED}

    def resources(self, stack_id: str) -> list[dict]:
        return self.rows('StackResourceSummaries', 'cloudformation', 'list-stack-resources', '--stack-name', stack_id)

    @cached_property
    def recorded(self) -> dict[tuple[str, str], list[Recorded]]:
        """Every deleted stack that recorded a resource, by resource type and physical id."""
        unread = [stack_id for stack_id in self.deleted_stacks if stack_id not in self.history]
        self.history.update(zip(unread, in_parallel(self.resources, unread)))
        found = defaultdict(list)
        for stack_id, stack in self.deleted_stacks.items():
            for item in self.history[stack_id]:
                if item.get('PhysicalResourceId'):
                    found[item['ResourceType'], item['PhysicalResourceId']].append(
                        Recorded(stack, item['LogicalResourceId'], item['ResourceStatus']))
        return dict(found)

    def deleted_stack(self, stack_id: str) -> dict:
        """The stack as AWS describes it now; an answer that it does not exist proves nothing and is an error."""
        if stack_id not in self._described:
            stacks = self.rows('Stacks', 'cloudformation', 'describe-stacks', '--stack-name', stack_id)
            if len(stacks) != 1:
                raise ObservationError('a deleted stack could not be described')
            self._described[stack_id] = stacks[0]
        return self._described[stack_id]

    def _live_stack_text(self, stack: dict) -> str:
        hidden = [item['ParameterKey'] for item in stack.get('Parameters') or []
                  if item.get('ParameterValue') == MASKED and item['ParameterKey'] not in HIDDEN_TOKENS]
        if hidden:
            raise ObservationError(f'a live stack hides the value of {len(hidden)} parameters')
        template = self.aws('cloudformation', 'get-template', '--stack-name', stack['StackId'])['TemplateBody']
        return json.dumps([stack, self.resources(stack['StackId']), template])

    @cached_property
    def live_text(self) -> str:
        """All that live stacks, gate-named or not, say: parameters, outputs, resources and templates."""
        described = self.rows('Stacks', 'cloudformation', 'describe-stacks')
        if not {stack['StackId'] for stack in self.live_stacks} <= {stack['StackId'] for stack in described}:
            raise ObservationError('a live stack could not be described')
        return '\n'.join(in_parallel(self._live_stack_text, described)).casefold()

    @cached_property
    def snapshots(self) -> list[dict]:
        return [snapshot for kind in ('manual', 'automated', 'awsbackup') for snapshot in self.rows(
            'DBSnapshots', 'rds', 'describe-db-snapshots', '--snapshot-type', kind)]

    @cached_property
    def databases(self) -> list[dict]:
        return self.rows('DBInstances', 'rds', 'describe-db-instances')

    @cached_property
    def vaults(self) -> dict[str, dict]:
        return {item['BackupVaultName']: item
                for item in self.rows('BackupVaultList', 'backup', 'list-backup-vaults')}

    def recovery_points(self, vault: str) -> list[dict]:
        if vault not in self._points:
            self._points[vault] = self.rows('RecoveryPoints', 'backup', 'list-recovery-points-by-backup-vault',
                                            '--backup-vault-name', vault)
        return self._points[vault]

    @cached_property
    def buckets(self) -> dict[str, dict]:
        return {item['Name']: item for item in self.rows('Buckets', 's3api', 'list-buckets')}

    @cached_property
    def log_groups(self) -> dict[str, dict]:
        return {item['logGroupName']: item for item in self.rows('logGroups', 'logs', 'describe-log-groups')}

    @cached_property
    def secrets(self) -> dict[str, dict]:
        """Every secret by ARN, those already scheduled for deletion included."""
        return {item['ARN']: item for item in self.rows(
            'SecretList', 'secretsmanager', 'list-secrets', '--include-planned-deletion')}

    @cached_property
    def trails(self) -> list[dict]:
        return self.rows('trailList', 'cloudtrail', 'describe-trails')

    @cached_property
    def config_recorders(self) -> list[dict]:
        return self.rows('ConfigurationRecorders', 'configservice', 'describe-configuration-recorders')

    @cached_property
    def config_channels(self) -> list[dict]:
        return self.rows('DeliveryChannels', 'configservice', 'describe-delivery-channels')

    @cached_property
    def key_aliases(self) -> dict[str, str]:
        return {item['AliasName']: item.get('TargetKeyId', '') for item in self.rows('Aliases', 'kms', 'list-aliases')}
