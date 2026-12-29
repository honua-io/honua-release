"""An account that still holds what deleted stacks left, answering the reads that look for it.

Every listing is paged one item at a time, with the token names of the real services, and the tag index also names
resources that are already gone, as the real one does.
"""
from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any

from launch_stack_aws import AwsCommandError

ACCOUNT = '000000000000'
REGION = 'us-east-1'


def option(args: tuple[str, ...], name: str) -> str | None:
    return args[args.index(name) + 1] if name in args else None


def bucket_arn(name: str) -> str:
    return f'arn:aws:s3:::{name}'


def key_arn(key_id: str) -> str:
    return f'arn:aws:kms:{REGION}:{ACCOUNT}:key/{key_id}'


def secret_arn(name: str) -> str:
    return f'arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{name}'


def log_group_arn(name: str) -> str:
    return f'arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{name}'


def snapshot_arn(name: str) -> str:
    return f'arn:aws:rds:{REGION}:{ACCOUNT}:snapshot:{name}'


def failed(service: str, operation: str, code: str) -> AwsCommandError:
    return AwsCommandError(f'aws {service} {operation} failed ({code})', code)


class LeftoverAccount:
    def __init__(self) -> None:
        self.buckets: dict[str, str] = {}
        self.log_groups: dict[str, int] = {}
        self.secrets: dict[str, dict] = {}
        self.keys: dict[str, str] = {}
        self.snapshots: list[dict] = []
        self.tagged: dict[str, dict[str, str]] = {}
        self.errors: dict[str, str] = {}
        self._answers: dict[tuple[str, str], Callable[[tuple[str, ...]], dict]] = {
            ('s3api', 'list-buckets'): self._list_buckets,
            ('logs', 'describe-log-groups'): self._describe_log_groups,
            ('secretsmanager', 'describe-secret'): self._describe_secret,
            ('kms', 'describe-key'): self._describe_key,
            ('rds', 'describe-db-snapshots'): self._describe_db_snapshots,
            ('resourcegroupstaggingapi', 'get-resources'): self._get_resources,
        }

    def add_snapshot(self, name: str, instance: str, created: str) -> None:
        self.snapshots.append({'DBSnapshotIdentifier': name, 'DBInstanceIdentifier': instance,
                               'SnapshotCreateTime': created})

    def answers(self, service: str, operation: str) -> bool:
        return (service, operation) in self._answers

    def __call__(self, service: str, operation: str, *args: str) -> dict:
        if operation in self.errors:
            raise failed(service, operation, self.errors[operation])
        return self._answers[service, operation](args)

    @staticmethod
    def _page(items: list, args: tuple[str, ...], names: tuple[str, str, str]) -> dict:
        key, token_name, token_option = names
        start = int(option(args, token_option) or 0)
        following = {token_name: str(start + 1)} if start + 1 < len(items) else {}
        return {key: items[start:start + 1], **following}

    def _list_buckets(self, args: tuple[str, ...]) -> dict:
        items = [{'Name': name, 'CreationDate': created} for name, created in self.buckets.items()]
        return self._page(items, args, ('Buckets', 'ContinuationToken', '--continuation-token'))

    def _describe_log_groups(self, args: tuple[str, ...]) -> dict:
        prefix = option(args, '--log-group-name-prefix') or ''
        items = [{'logGroupName': name, 'creationTime': created} for name, created in self.log_groups.items()
                 if name.startswith(prefix)]
        return self._page(items, args, ('logGroups', 'nextToken', '--next-token'))

    def _describe_secret(self, args: tuple[str, ...]) -> dict:
        arn = option(args, '--secret-id')
        if arn not in self.secrets:
            raise failed('secretsmanager', 'describe-secret', 'ResourceNotFoundException')
        return {'ARN': arn, **self.secrets[arn]}

    def _describe_key(self, args: tuple[str, ...]) -> dict:
        key_id = option(args, '--key-id')
        if key_id not in self.keys:
            raise failed('kms', 'describe-key', 'NotFoundException')
        return {'KeyMetadata': {'KeyId': key_id, 'KeyState': self.keys[key_id]}}

    def _describe_db_snapshots(self, args: tuple[str, ...]) -> dict:
        instance, name = option(args, '--db-instance-identifier'), option(args, '--db-snapshot-identifier')
        if instance is None and name is None:
            raise failed('rds', 'describe-db-snapshots', 'AccessDenied')
        items = [item for item in self.snapshots
                 if item['DBInstanceIdentifier'] == instance or item['DBSnapshotIdentifier'] == name]
        if name and not items:
            raise failed('rds', 'describe-db-snapshots', 'DBSnapshotNotFound')
        return self._page(items, args, ('DBSnapshots', 'Marker', '--marker'))

    def _get_resources(self, args: tuple[str, ...]) -> dict:
        filters = json.loads(option(args, '--tag-filters') or '[]')
        types = args[args.index('--resource-type-filters') + 1:]
        services = {name.split(':')[0] for name in types}
        items = [{'ResourceARN': arn, 'Tags': [{'Key': key, 'Value': value} for key, value in tags.items()]}
                 for arn, tags in self.tagged.items()
                 if arn.split(':')[2] in services
                 and all(tags.get(item['Key']) in item['Values'] for item in filters)]
        return self._page(items, args, ('ResourceTagMappingList', 'PaginationToken', '--pagination-token'))
