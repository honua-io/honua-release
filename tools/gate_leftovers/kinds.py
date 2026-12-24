"""The kinds of resource a deleted gate stack keeps: how each is found, described and deleted."""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
import re
from typing import Any, Callable, Iterable

from gate_buckets import answer_unless, delete_bucket
from gate_leftovers.account import Account, Recorded, in_parallel
from launch_stack_observations import ObservationError

SNAPSHOT, RECOVERY_POINT, VAULT, BUCKET = 'rds-snapshot', 'backup-recovery-point', 'backup-vault', 's3-bucket'
LOG_GROUP, SERVICE_LOG_GROUP, PARAMETER = 'log-group', 'service-log-group', 'ssm-parameter'
USER_POOL, SECRET, KEY, ROLE = 'cognito-user-pool', 'secret', 'kms-key', 'iam-role'
DATABASE_TYPE, CLUSTER_TYPE, VAULT_TYPE = 'AWS::RDS::DBInstance', 'AWS::ECS::Cluster', 'AWS::Backup::BackupVault'
# The template resources this tool can delete themselves; snapshots, recovery points and service logs derive from others.
RECORDED_TYPES = {
    VAULT: VAULT_TYPE, BUCKET: 'AWS::S3::Bucket', LOG_GROUP: 'AWS::Logs::LogGroup', PARAMETER: 'AWS::SSM::Parameter',
    USER_POOL: 'AWS::Cognito::UserPool', SECRET: 'AWS::SecretsManager::Secret', KEY: 'AWS::KMS::Key',
    ROLE: 'AWS::IAM::Role',
}
# What CloudFormation records for a resource it left in place when it deleted the stack.
KEPT = 'DELETE_SKIPPED'
SECRET_RECOVERY_DAYS = '7'
# The longest waiting period KMS offers. The key is unusable from the start of it, but the deletion can be cancelled.
KEY_WAITING_DAYS = '30'
SERVICE_LOG_GROUP_RE = re.compile(r'^/aws/(?P<service>rds/instance|ecs/containerinsights)/(?P<source>[^/]+)/')
SERVICE_SOURCES = {'rds/instance': DATABASE_TYPE, 'ecs/containerinsights': CLUSTER_TYPE}
BYTES_PER_GIB = 1024 ** 3
SCHEDULED_KEY_STATES = frozenset({'PendingDeletion', 'PendingReplicaDeletion'})


@dataclass(frozen=True)
class Leftover:
    """Something that may exist and that a deleted stack recorded, or whose source a deleted stack recorded."""

    kind: str
    identifier: str
    owners: tuple[Recorded, ...]
    container: str = ''


@dataclass(frozen=True)
class Details:
    created: str
    tags: dict[str, str]
    size_bytes: int | None = None
    names: tuple[str, ...] = ()
    problem: str = ''
    scheduled: bool = False


@dataclass(frozen=True)
class Kind:
    find: Callable[[Account], list[Leftover]]
    describe: Callable[[Account, Leftover], Details | None]
    delete: Callable[[Any, Leftover], None]
    carries_gate_tag: bool = True
    # What one listing already shows to exist, so that nothing of a refused resource itself is read.
    listed: Callable[[Account], dict[str, dict]] | None = None
    # A size that takes a reading of the content, for candidates only.
    measure: Callable[[Account, str], int] | None = None


def _tags(items: Iterable[dict] | None, prefix: str = '') -> dict[str, str]:
    return {item[f'{prefix}Key']: item[f'{prefix}Value'] for item in items or []}


def _recorded_as(kind: str) -> Callable[[Account], list[Leftover]]:
    def find(account: Account) -> list[Leftover]:
        return [Leftover(kind, physical_id, tuple(owners))
                for (recorded_type, physical_id), owners in account.recorded.items()
                if recorded_type == RECORDED_TYPES[kind] and any(owner.status == KEPT for owner in owners)]
    return find


def _find_snapshots(account: Account) -> list[Leftover]:
    return [Leftover(SNAPSHOT, item['DBSnapshotIdentifier'],
                     tuple(account.recorded.get((DATABASE_TYPE, item['DBInstanceIdentifier']), ())))
            for item in account.snapshots if item['SnapshotType'] == 'manual']


def _describe_snapshot(account: Account, leftover: Leftover) -> Details | None:
    for item in account.snapshots:
        if item['DBSnapshotIdentifier'] == leftover.identifier:
            problem = '' if item['Status'] == 'available' else 'the snapshot is not in the available state'
            return Details(item['SnapshotCreateTime'], _tags(item['TagList']),
                           item['AllocatedStorage'] * BYTES_PER_GIB, (item['DBInstanceIdentifier'],), problem)
    return None


def _delete_snapshot(aws: Any, leftover: Leftover) -> None:
    aws('rds', 'delete-db-snapshot', '--db-snapshot-identifier', leftover.identifier)


def _find_recovery_points(account: Account) -> list[Leftover]:
    vaults = [vault for vault in _recorded_as(VAULT)(account) if vault.identifier in account.vaults]
    points = in_parallel(lambda vault: account.recovery_points(vault.identifier), vaults)
    return [Leftover(RECOVERY_POINT, point['RecoveryPointArn'], vault.owners, container=vault.identifier)
            for vault, held in zip(vaults, points) for point in held]


def _vault_details(account: Account, vault: str) -> Details | None:
    item = account.vaults.get(vault)
    if item is None:
        return None
    tags = account.aws('backup', 'list-tags', '--resource-arn', item['BackupVaultArn'])['Tags']
    return Details(item['CreationDate'], tags, names=(item['BackupVaultArn'],),
                   problem='the vault is locked' if item.get('Locked') else '')


def _describe_recovery_point(account: Account, leftover: Leftover) -> Details | None:
    """The point with its vault's tags: a recovery point is the vault's content, as objects are a bucket's."""
    vault = _vault_details(account, leftover.container)
    if vault is None:
        return None
    for point in account.recovery_points(leftover.container):
        if point['RecoveryPointArn'] == leftover.identifier:
            return Details(point['CreationDate'], vault.tags, point.get('BackupSizeInBytes'), vault.names, vault.problem)
    return None


def _delete_recovery_point(aws: Any, leftover: Leftover) -> None:
    """AWS accepts a deletion it lacks the rights for and only marks the point expired, so its state is read back."""
    point = ('--backup-vault-name', leftover.container, '--recovery-point-arn', leftover.identifier)
    aws('backup', 'delete-recovery-point', *point)
    answer = answer_unless(aws, {'ResourceNotFoundException'}, 'backup', 'describe-recovery-point', *point)
    if answer is not None and answer['Status'] != 'DELETING':
        raise ObservationError('AWS accepted the deletion of the recovery point but did not delete it')


def _describe_vault(account: Account, leftover: Leftover) -> Details | None:
    return _vault_details(account, leftover.identifier)


def _delete_vault(aws: Any, leftover: Leftover) -> None:
    aws('backup', 'delete-backup-vault', '--backup-vault-name', leftover.identifier)


def _bucket_size(account: Account, bucket: str) -> int:
    versions = account.aws('s3api', 'list-object-versions', '--bucket', bucket).get('Versions') or []
    return sum(item['Size'] for item in versions)


def _describe_bucket(account: Account, leftover: Leftover) -> Details | None:
    item = account.buckets.get(leftover.identifier)
    if item is None:
        return None
    name = ('--bucket', leftover.identifier)
    tagging = answer_unless(account.aws, {'NoSuchTagSet'}, 's3api', 'get-bucket-tagging', *name)
    lock = answer_unless(account.aws, {'ObjectLockConfigurationNotFoundError'},
                         's3api', 'get-object-lock-configuration', *name)
    return Details(item['CreationDate'], _tags((tagging or {}).get('TagSet')),
                   problem='' if lock is None else 'the bucket has Object Lock')


def _delete_bucket(aws: Any, leftover: Leftover) -> None:
    delete_bucket(aws, leftover.identifier)


def _find_service_log_groups(account: Account) -> list[Leftover]:
    """Log groups that RDS and ECS made for a recorded database or cluster; they carry no tags."""
    found = []
    for name in account.log_groups:
        match = SERVICE_LOG_GROUP_RE.match(name)
        owners = account.recorded.get((SERVICE_SOURCES[match['service']], match['source']), ()) if match else ()
        if owners:
            found.append(Leftover(SERVICE_LOG_GROUP, name, tuple(owners)))
    return found


def _log_group_created(item: dict) -> str:
    return dt.datetime.fromtimestamp(item['creationTime'] / 1000, dt.timezone.utc).isoformat()


def _describe_service_log_group(account: Account, leftover: Leftover) -> Details | None:
    item = account.log_groups.get(leftover.identifier)
    source = SERVICE_LOG_GROUP_RE.match(leftover.identifier)['source']
    return item and Details(_log_group_created(item), {}, item.get('storedBytes'), (source,))


def _describe_log_group(account: Account, leftover: Leftover) -> Details | None:
    item = account.log_groups.get(leftover.identifier)
    if item is None:
        return None
    tags = account.aws('logs', 'list-tags-for-resource', '--resource-arn', item['arn'].removesuffix(':*'))['tags']
    return Details(_log_group_created(item), tags, item.get('storedBytes'))


def _delete_log_group(aws: Any, leftover: Leftover) -> None:
    aws('logs', 'delete-log-group', '--log-group-name', leftover.identifier)


def _describe_parameter(account: Account, leftover: Leftover) -> Details | None:
    """SSM tells no creation date; the last change stands in for it, so a later write withdraws the approval."""
    item = account.parameters.get(leftover.identifier)
    if item is None:
        return None
    tags = account.rows('TagList', 'ssm', 'list-tags-for-resource', '--resource-type', 'Parameter',
                        '--resource-id', leftover.identifier)
    return Details(item['LastModifiedDate'], _tags(tags))


def _delete_parameter(aws: Any, leftover: Leftover) -> None:
    aws('ssm', 'delete-parameter', '--name', leftover.identifier)


def _describe_user_pool(account: Account, leftover: Leftover) -> Details | None:
    answer = answer_unless(account.aws, {'ResourceNotFoundException'},
                           'cognito-idp', 'describe-user-pool', '--user-pool-id', leftover.identifier)
    return answer and Details(answer['UserPool']['CreationDate'], answer['UserPool'].get('UserPoolTags') or {})


def _delete_user_pool(aws: Any, leftover: Leftover) -> None:
    pool = ('--user-pool-id', leftover.identifier)
    # The update resets what it does not name; without its tags a pool that then fails to go could not be judged again.
    tags = aws('cognito-idp', 'describe-user-pool', *pool)['UserPool'].get('UserPoolTags') or {}
    own_tags = {key: value for key, value in tags.items() if not key.startswith('aws:')}
    aws('cognito-idp', 'update-user-pool', *pool, '--deletion-protection', 'INACTIVE',
        '--user-pool-tags', json.dumps(own_tags))
    aws('cognito-idp', 'delete-user-pool', *pool)


def _describe_secret(account: Account, leftover: Leftover) -> Details | None:
    item = account.secrets.get(leftover.identifier)
    if item is None:
        return None
    return Details(item['CreatedDate'], _tags(item.get('Tags')), names=(item['Name'],),
                   scheduled=bool(item.get('DeletedDate')))


def _delete_secret(aws: Any, leftover: Leftover) -> None:
    aws('secretsmanager', 'delete-secret', '--secret-id', leftover.identifier,
        '--recovery-window-in-days', SECRET_RECOVERY_DAYS)


def _describe_key(account: Account, leftover: Leftover) -> Details | None:
    key = ('--key-id', leftover.identifier)
    answer = answer_unless(account.aws, {'NotFoundException'}, 'kms', 'describe-key', *key)
    if answer is None:
        return None
    metadata = answer['KeyMetadata']
    problem = '' if metadata['KeyManager'] == 'CUSTOMER' else 'the key is managed by AWS'
    tags = account.rows('Tags', 'kms', 'list-resource-tags', *key)
    aliases = tuple(alias for alias, target in account.key_aliases.items() if target == leftover.identifier)
    return Details(metadata['CreationDate'], _tags(tags, 'Tag'), names=aliases, problem=problem,
                   scheduled=metadata['KeyState'] in SCHEDULED_KEY_STATES)


def _schedule_key_deletion(aws: Any, leftover: Leftover) -> None:
    aws('kms', 'schedule-key-deletion', '--key-id', leftover.identifier, '--pending-window-in-days', KEY_WAITING_DAYS)


def _describe_role(account: Account, leftover: Leftover) -> Details | None:
    answer = answer_unless(account.aws, {'NoSuchEntity'}, 'iam', 'get-role', '--role-name', leftover.identifier)
    return answer and Details(answer['Role']['CreateDate'], _tags(answer['Role'].get('Tags')))


def _delete_role(aws: Any, leftover: Leftover) -> None:
    role = ('--role-name', leftover.identifier)
    for policy in aws('iam', 'list-role-policies', *role)['PolicyNames']:
        aws('iam', 'delete-role-policy', *role, '--policy-name', policy)
    for policy in aws('iam', 'list-attached-role-policies', *role)['AttachedPolicies']:
        aws('iam', 'detach-role-policy', *role, '--policy-arn', policy['PolicyArn'])
    aws('iam', 'delete-role', *role)


# In the order of deletion: snapshots and other encrypted content go before the keys that encrypt them.
KINDS = {
    SNAPSHOT: Kind(_find_snapshots, _describe_snapshot, _delete_snapshot),
    RECOVERY_POINT: Kind(_find_recovery_points, _describe_recovery_point, _delete_recovery_point),
    VAULT: Kind(_recorded_as(VAULT), _describe_vault, _delete_vault),
    BUCKET: Kind(_recorded_as(BUCKET), _describe_bucket, _delete_bucket,
                 listed=lambda account: account.buckets, measure=_bucket_size),
    LOG_GROUP: Kind(_recorded_as(LOG_GROUP), _describe_log_group, _delete_log_group),
    SERVICE_LOG_GROUP: Kind(_find_service_log_groups, _describe_service_log_group, _delete_log_group,
                            carries_gate_tag=False),
    PARAMETER: Kind(_recorded_as(PARAMETER), _describe_parameter, _delete_parameter),
    USER_POOL: Kind(_recorded_as(USER_POOL), _describe_user_pool, _delete_user_pool),
    SECRET: Kind(_recorded_as(SECRET), _describe_secret, _delete_secret),
    KEY: Kind(_recorded_as(KEY), _describe_key, _schedule_key_deletion),
    ROLE: Kind(_recorded_as(ROLE), _describe_role, _delete_role),
}


def is_listed(account: Account, leftover: Leftover) -> bool:
    listed = KINDS[leftover.kind].listed
    return listed is not None and leftover.identifier in listed(account)


def size_of(account: Account, leftover: Leftover, details: Details) -> int | None:
    measure = KINDS[leftover.kind].measure
    return measure(account, leftover.identifier) if measure else details.size_bytes


def describe(account: Account, leftover: Leftover) -> Details | None:
    """What this reading of the account says about it, or None when it does not exist."""
    known = (leftover.kind, leftover.identifier, leftover.container)
    if known not in account.described:
        account.described[known] = KINDS[leftover.kind].describe(account, leftover)
    return account.described[known]
