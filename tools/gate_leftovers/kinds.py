"""The kinds of resource a deleted gate stack keeps: how each is found, described and deleted."""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
from typing import Any, Callable, Iterable

from gate_buckets import answer_unless, delete_bucket
from gate_leftovers.account import Account, Recorded, in_parallel

SNAPSHOT, RECOVERY_POINT, VAULT, BUCKET = 'rds-snapshot', 'backup-recovery-point', 'backup-vault', 's3-bucket'
LOG_GROUP, SERVICE_LOG_GROUP, PARAMETER = 'log-group', 'service-log-group', 'ssm-parameter'
USER_POOL, SECRET, KEY, ROLE = 'cognito-user-pool', 'secret', 'kms-key', 'iam-role'
DATABASE_TYPE, CLUSTER_TYPE, VAULT_TYPE = 'AWS::RDS::DBInstance', 'AWS::ECS::Cluster', 'AWS::Backup::BackupVault'
# What CloudFormation records for a resource it left in place when it deleted the stack.
KEPT = 'DELETE_SKIPPED'
SECRET_RECOVERY_DAYS = '7'
# The longest waiting period KMS offers. The key is unusable from the start of it, but the deletion can be cancelled.
KEY_WAITING_DAYS = '30'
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


@dataclass(frozen=True)
class Kind:
    find: Callable[[Account], list[Leftover]]
    describe: Callable[[Account, Leftover], Details | None]
    delete: Callable[[Any, Leftover], None]
    carries_gate_tag: bool = True


def _tags(items: Iterable[dict] | None, prefix: str = '') -> dict[str, str]:
    return {item[f'{prefix}Key']: item[f'{prefix}Value'] for item in items or []}


def _recorded_as(kind: str, resource_type: str) -> Callable[[Account], list[Leftover]]:
    def find(account: Account) -> list[Leftover]:
        return [Leftover(kind, physical_id, tuple(owners))
                for (recorded_type, physical_id), owners in account.recorded.items()
                if recorded_type == resource_type and any(owner.status == KEPT for owner in owners)]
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
                           item['AllocatedStorage'] * BYTES_PER_GIB, problem=problem)
    return None


def _delete_snapshot(aws: Any, leftover: Leftover) -> None:
    aws('rds', 'delete-db-snapshot', '--db-snapshot-identifier', leftover.identifier)


def _find_recovery_points(account: Account) -> list[Leftover]:
    vaults = [vault for vault in _recorded_as(VAULT, VAULT_TYPE)(account) if vault.identifier in account.vaults]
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
    aws('backup', 'delete-recovery-point', '--backup-vault-name', leftover.container,
        '--recovery-point-arn', leftover.identifier)


def _describe_vault(account: Account, leftover: Leftover) -> Details | None:
    return _vault_details(account, leftover.identifier)


def _delete_vault(aws: Any, leftover: Leftover) -> None:
    aws('backup', 'delete-backup-vault', '--backup-vault-name', leftover.identifier)


def _bucket_size(account: Account, bucket: str) -> int | None:
    """The last daily measurement of the bucket; none exists for a new or an empty one."""
    points = account.aws(
        'cloudwatch', 'get-metric-statistics', '--namespace', 'AWS/S3', '--metric-name', 'BucketSizeBytes',
        '--dimensions', f'Name=BucketName,Value={bucket}', 'Name=StorageType,Value=StandardStorage',
        '--start-time', (account.now - dt.timedelta(days=3)).isoformat(), '--end-time', account.now.isoformat(),
        '--period', '86400', '--statistics', 'Average').get('Datapoints') or []
    return int(max(points, key=lambda point: point['Timestamp'])['Average']) if points else None


def _describe_bucket(account: Account, leftover: Leftover) -> Details | None:
    item = account.buckets.get(leftover.identifier)
    if item is None:
        return None
    name = ('--bucket', leftover.identifier)
    tagging = answer_unless(account.aws, {'NoSuchTagSet'}, 's3api', 'get-bucket-tagging', *name)
    lock = answer_unless(account.aws, {'ObjectLockConfigurationNotFoundError'},
                         's3api', 'get-object-lock-configuration', *name)
    return Details(item['CreationDate'], _tags((tagging or {}).get('TagSet')),
                   _bucket_size(account, leftover.identifier),
                   problem='' if lock is None else 'the bucket has Object Lock')


def _delete_bucket(aws: Any, leftover: Leftover) -> None:
    delete_bucket(aws, leftover.identifier)


def _find_service_log_groups(account: Account) -> list[Leftover]:
    """Log groups that RDS and ECS made for a recorded database or cluster; they carry no tags."""
    found = []
    for name in account.log_groups:
        parts = name.split('/')
        source = {'/aws/rds/instance': DATABASE_TYPE, '/aws/ecs/containerinsights': CLUSTER_TYPE}.get(
            '/'.join(parts[:4]))
        owners = account.recorded.get((source, parts[4]), ()) if source and len(parts) > 5 else ()
        if owners:
            found.append(Leftover(SERVICE_LOG_GROUP, name, tuple(owners)))
    return found


def _log_group_created(item: dict) -> str:
    return dt.datetime.fromtimestamp(item['creationTime'] / 1000, dt.timezone.utc).isoformat()


def _describe_service_log_group(account: Account, leftover: Leftover) -> Details | None:
    item = account.log_groups.get(leftover.identifier)
    return item and Details(_log_group_created(item), {}, item.get('storedBytes'))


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
    found = account.rows('Parameters', 'ssm', 'describe-parameters', '--parameter-filters',
                         f'Key=Name,Option=Equals,Values={leftover.identifier}')
    if not found:
        return None
    tags = account.rows('TagList', 'ssm', 'list-tags-for-resource', '--resource-type', 'Parameter',
                        '--resource-id', leftover.identifier)
    return Details(found[0]['LastModifiedDate'], _tags(tags))


def _delete_parameter(aws: Any, leftover: Leftover) -> None:
    aws('ssm', 'delete-parameter', '--name', leftover.identifier)


def _describe_user_pool(account: Account, leftover: Leftover) -> Details | None:
    answer = answer_unless(account.aws, {'ResourceNotFoundException'},
                           'cognito-idp', 'describe-user-pool', '--user-pool-id', leftover.identifier)
    return answer and Details(answer['UserPool']['CreationDate'], answer['UserPool'].get('UserPoolTags') or {})


def _delete_user_pool(aws: Any, leftover: Leftover) -> None:
    pool = ('--user-pool-id', leftover.identifier)
    aws('cognito-idp', 'update-user-pool', *pool, '--deletion-protection', 'INACTIVE')
    aws('cognito-idp', 'delete-user-pool', *pool)


def _describe_secret(account: Account, leftover: Leftover) -> Details | None:
    item = account.secrets.get(leftover.identifier)
    if item is None:
        return None
    problem = 'the secret is already scheduled for deletion' if item.get('DeletedDate') else ''
    return Details(item['CreatedDate'], _tags(item.get('Tags')), names=(item['Name'],), problem=problem)


def _delete_secret(aws: Any, leftover: Leftover) -> None:
    aws('secretsmanager', 'delete-secret', '--secret-id', leftover.identifier,
        '--recovery-window-in-days', SECRET_RECOVERY_DAYS)


def _describe_key(account: Account, leftover: Leftover) -> Details | None:
    key = ('--key-id', leftover.identifier)
    answer = answer_unless(account.aws, {'NotFoundException'}, 'kms', 'describe-key', *key)
    if answer is None:
        return None
    metadata = answer['KeyMetadata']
    problem = ''
    if metadata['KeyManager'] != 'CUSTOMER':
        problem = 'the key is managed by AWS'
    elif metadata['KeyState'] in SCHEDULED_KEY_STATES:
        problem = 'the key is already scheduled for deletion'
    tags = account.rows('Tags', 'kms', 'list-resource-tags', *key)
    aliases = tuple(alias for alias, target in account.key_aliases.items() if target == leftover.identifier)
    return Details(metadata['CreationDate'], _tags(tags, 'Tag'), names=aliases, problem=problem)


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
    VAULT: Kind(_recorded_as(VAULT, VAULT_TYPE), _describe_vault, _delete_vault),
    BUCKET: Kind(_recorded_as(BUCKET, 'AWS::S3::Bucket'), _describe_bucket, _delete_bucket),
    LOG_GROUP: Kind(_recorded_as(LOG_GROUP, 'AWS::Logs::LogGroup'), _describe_log_group, _delete_log_group),
    SERVICE_LOG_GROUP: Kind(_find_service_log_groups, _describe_service_log_group, _delete_log_group,
                            carries_gate_tag=False),
    PARAMETER: Kind(_recorded_as(PARAMETER, 'AWS::SSM::Parameter'), _describe_parameter, _delete_parameter),
    USER_POOL: Kind(_recorded_as(USER_POOL, 'AWS::Cognito::UserPool'), _describe_user_pool, _delete_user_pool),
    SECRET: Kind(_recorded_as(SECRET, 'AWS::SecretsManager::Secret'), _describe_secret, _delete_secret),
    KEY: Kind(_recorded_as(KEY, 'AWS::KMS::Key'), _describe_key, _schedule_key_deletion),
    ROLE: Kind(_recorded_as(ROLE, 'AWS::IAM::Role'), _describe_role, _delete_role),
}
