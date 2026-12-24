"""Who still uses a leftover: the resources that have to be gone before it may be deleted."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field

from gate_buckets import NO_BUCKET, answer_unless
from gate_leftovers.account import READ_ERRORS, Account, ReadOnce, in_parallel
from gate_leftovers.kinds import (
    BUCKET, KEY, KINDS, LOG_GROUP, PARAMETER, RECOVERY_POINT, ROLE, SECRET, SERVICE_LOG_GROUP, SNAPSHOT, VAULT, Leftover,
    describe, is_listed,
)
from launch_stack_observations import ObservationError

User = tuple[str, str]
NO_ENCRYPTION = NO_BUCKET | {'ServerSideEncryptionConfigurationNotFoundError'}
AWS_ALIASES = 'alias/aws/'
# Stands for a reference that could not be read; it resolves to no key.
UNREADABLE = 'alias/unreadable'
SNAPSHOT_KINDS = {'manual': SNAPSHOT, 'automated': 'automated-snapshot'}


@dataclass
class KeyUse:
    users: dict[str, set[User]] = field(default_factory=dict)
    # Resources whose key could not be read or resolved: any key could be theirs.
    unknown: set[User] = field(default_factory=set)


class Usage:
    def __init__(self, account: Account) -> None:
        self._account = account

    def users_of(self, leftover: Leftover) -> set[User]:
        find = {SNAPSHOT: self._source_database, SERVICE_LOG_GROUP: self._source_database, VAULT: self._vault_points, BUCKET: self._bucket_writers,
                KEY: self._key_users, ROLE: self._recorders}.get(leftover.kind)
        return find(leftover) if find else set()

    def unknown_users(self, leftover: Leftover) -> set[User]:
        """Resources that may use this key: what they are encrypted with could not be established."""
        return self.key_use.unknown if leftover.kind == KEY else set()

    def _source_database(self, leftover: Leftover) -> set[User]:
        sources = describe(self._account, leftover).names
        return {('database', item['DBInstanceIdentifier']) for item in self._account.databases
                if item['DBInstanceIdentifier'] in sources}

    def _vault_points(self, vault: Leftover) -> set[User]:
        return {(RECOVERY_POINT, point['RecoveryPointArn'])
                for point in self._account.recovery_points(vault.identifier)}

    def _bucket_writers(self, bucket: Leftover) -> set[User]:
        trails = {('trail', item['Name']) for item in self._account.trails
                  if item.get('S3BucketName') == bucket.identifier}
        return trails | {('config-channel', item['name']) for item in self._account.config_channels
                         if item.get('s3BucketName') == bucket.identifier}

    def _recorders(self, role: Leftover) -> set[User]:
        return {('config-recorder', item['name']) for item in self._account.config_recorders
                if item['roleARN'].rsplit('/', 1)[-1] == role.identifier}

    def _key_users(self, key: Leftover) -> set[User]:
        return self.key_use.users.get(key.identifier, set()) | self.key_use.unknown | self._kept_beside(key)

    def _kept_beside(self, key: Leftover) -> set[User]:
        """What is left of the key's own stacks. Its secrets count until their recovery window is over."""
        stack_ids = {owner.stack['StackId'] for owner in key.owners}
        return {(leftover.kind, leftover.identifier) for leftover in self._content
                if stack_ids & {owner.stack['StackId'] for owner in leftover.owners}
                and (is_listed(self._account, leftover) or describe(self._account, leftover) is not None)}

    @ReadOnce
    def _content(self) -> list[Leftover]:
        return [leftover for name, kind in KINDS.items() if name not in (KEY, ROLE)
                for leftover in kind.find(self._account)]

    @ReadOnce
    def key_use(self) -> KeyUse:
        use = KeyUse()
        for user, reference in [*self._listed_key_references(), *self._bucket_key_references()]:
            try:
                key_id = self._key_id(reference) if reference else ''
            except ObservationError:
                use.unknown.add(user)
                continue
            use.users.setdefault(key_id, set()).add(user)
        return use

    def _key_id(self, reference: str) -> str:
        if 'alias/' not in reference:
            return reference.rsplit('/', 1)[-1]
        alias = 'alias/' + reference.split('alias/', 1)[1]
        if alias.startswith(AWS_ALIASES):
            return ''
        target = self._account.key_aliases.get(alias)
        if not target:
            raise ObservationError('a key alias has no key')
        return target

    def _listed_key_references(self) -> Iterator[tuple[User, str | None]]:
        account = self._account
        for item in account.snapshots:
            kind = SNAPSHOT_KINDS.get(item['SnapshotType'])
            user = (kind, item['DBSnapshotIdentifier']) if kind else (RECOVERY_POINT, item['DBSnapshotArn'])
            yield user, item.get('KmsKeyId')
        for item in account.databases:
            for reference in (item.get('KmsKeyId'), item.get('PerformanceInsightsKMSKeyId'),
                              (item.get('MasterUserSecret') or {}).get('KmsKeyId')):
                yield ('database', item['DBInstanceIdentifier']), reference
        for arn, item in account.secrets.items():
            yield (SECRET, arn), item.get('KmsKeyId')
        for name, item in account.log_groups.items():
            yield (LOG_GROUP, name), item.get('kmsKeyId')
        for name, item in account.parameters.items():
            yield (PARAMETER, name), item.get('KeyId')
        for item in account.trails:
            yield ('trail', item['Name']), item.get('KmsKeyId')
        for item in account.config_channels:
            yield ('config-channel', item['name']), item.get('s3KmsKeyArn')
        yield from self._backup_key_references()

    def _backup_key_references(self) -> Iterator[tuple[User, str | None]]:
        vaults = self._account.vaults
        for name, points in zip(vaults, in_parallel(self._account.recovery_points, vaults)):
            yield (VAULT, name), vaults[name].get('EncryptionKeyArn')
            for point in points:
                yield (RECOVERY_POINT, point['RecoveryPointArn']), point.get('EncryptionKeyArn')

    def _bucket_key_references(self) -> list[tuple[User, str | None]]:
        buckets = self._account.buckets
        return [((BUCKET, name), reference)
                for name, references in zip(buckets, in_parallel(self._bucket_keys, buckets))
                for reference in references]

    def _bucket_keys(self, bucket: str) -> list[str | None]:
        try:
            answer = answer_unless(self._account.aws, NO_ENCRYPTION,
                                   's3api', 'get-bucket-encryption', '--bucket', bucket)
            rules = (answer or {}).get('ServerSideEncryptionConfiguration', {}).get('Rules', [])
            return [rule.get('ApplyServerSideEncryptionByDefault', {}).get('KMSMasterKeyID') for rule in rules]
        except READ_ERRORS:
            return [UNREADABLE]
