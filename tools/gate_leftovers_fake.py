"""An account with what gate stacks left behind, answering in the shapes of the AWS CLI."""
from __future__ import annotations

import datetime as dt
import json

from launch_stack_aws import AwsCommandError

ACCOUNT = '000000000000'
GATE_TAGS = {'HonuaGate': 'true'}
CREATED = '2026-11-10T08:00:00+00:00'
OLD_DELETION = '2026-11-10T10:00:00+00:00'
GATE = 'honua-gate-run-1'
WRITES = ('delete-', 'schedule-', 'update-', 'detach-', 'put-', 'create-', 'disable-')


def stack_id(name, serial='a1'):
    return f'arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/{name}/{serial}'


PROTECTED_STACK = stack_id('long-lived', 'b0')


def pairs(tags, prefix=''):
    return [{f'{prefix}Key': key, f'{prefix}Value': value} for key, value in tags.items()]


def option(args, name):
    return args[args.index(name) + 1]


def aws_refusal(operation, code):
    return AwsCommandError(f'aws fake {operation} failed ({code}): about honua-gate-secret-name', code)


class FakeAccount:
    def __init__(self):
        self.stacks, self.resources, self.templates = [], {}, {}
        self.snapshots, self.databases, self.points = {}, [], {}
        self.vaults, self.buckets, self.log_groups, self.parameters = {}, {}, {}, {}
        self.pools, self.secrets, self.keys, self.roles = {}, {}, {}, {}
        self.trails, self.recorders, self.channels, self.aliases, self.tagged = [], [], [], {}, []
        self.objects, self.locked_buckets, self.failing, self.calls = {}, set(), {}, []
        self.nodes, self.activations = {}, {}
        self.add_stack('long-lived', serial='b0', status='CREATE_COMPLETE')

    def add_stack(self, name, serial='a1', status='DELETE_COMPLETE', **fields):
        stack = {'StackName': name, 'StackId': stack_id(name, serial), 'StackStatus': status,
                 'CreationTime': CREATED, 'Tags': [], 'Parameters': [], **fields}
        if status == 'DELETE_COMPLETE':
            stack.setdefault('DeletionTime', OLD_DELETION)
        self.stacks.append(stack)
        self.resources[stack['StackId']] = []
        return stack

    def record(self, stack, resource, status='DELETE_SKIPPED'):
        logical_id, resource_type, physical_id = resource
        self.resources[stack['StackId']].append({
            'LogicalResourceId': logical_id, 'ResourceType': resource_type,
            'PhysicalResourceId': physical_id, 'ResourceStatus': status})

    def leave_snapshot(self, stack, key='key-1', tags=None):
        database = f"{stack['StackName']}-database-1"
        name = f'{database}-final'
        self.record(stack, ('Database', 'AWS::RDS::DBInstance', database), 'DELETE_COMPLETE')
        self.snapshots[name] = {
            'DBSnapshotIdentifier': name, 'DBInstanceIdentifier': database, 'SnapshotCreateTime': CREATED,
            'AllocatedStorage': 20, 'Status': 'available', 'SnapshotType': 'manual', 'KmsKeyId': f'arn:kms:key/{key}',
            'DBSnapshotArn': f'arn:aws:rds:snapshot:{name}', 'TagList': pairs(GATE_TAGS if tags is None else tags)}
        return name

    def leave_bucket(self, stack, logical_id='FilesBucket', tags=None):
        name = f"{stack['StackName']}-{logical_id.lower()}-x1"
        self.record(stack, (logical_id, 'AWS::S3::Bucket', name))
        self.buckets[name] = {'tags': GATE_TAGS if tags is None else tags, 'key': None}
        return name

    def leave_key(self, stack, name='key-1', tags=None):
        self.record(stack, ('StackKey', 'AWS::KMS::Key', name))
        self.keys[name] = {'state': 'Enabled', 'tags': GATE_TAGS if tags is None else tags}
        return name

    def leave_secret(self, stack, name='admin'):
        full = f"{stack['StackName']}/{name}"
        arn = f'arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:{full}-AbCdEf'
        self.record(stack, ('AdminSecret', 'AWS::SecretsManager::Secret', arn))
        self.secrets[arn] = {'ARN': arn, 'Name': full, 'CreatedDate': CREATED, 'Tags': pairs(GATE_TAGS)}
        return arn

    def leave_vault(self, stack):
        name = f"{stack['StackName']}-vault"
        self.record(stack, ('BackupVault', 'AWS::Backup::BackupVault', name))
        self.vaults[name] = {'BackupVaultName': name, 'BackupVaultArn': f'arn:vault:{name}', 'CreationDate': CREATED,
                             'EncryptionKeyArn': 'arn:kms:key/key-1', 'Locked': False}
        self.points[name] = [{'RecoveryPointArn': f'arn:point:{name}', 'CreationDate': CREATED}]
        return name

    def leave_role(self, stack):
        name = f"{stack['StackName']}-ConfigRecorderRole-1"
        self.record(stack, ('ConfigRecorderRole', 'AWS::IAM::Role', name))
        self.roles[name] = pairs(GATE_TAGS)
        return name

    def leave_log_group(self, stack):
        name = f"/honua/{stack['StackName']}/app"
        self.record(stack, ('ApplicationLogs', 'AWS::Logs::LogGroup', name))
        self.log_groups[name] = GATE_TAGS
        return name

    def leave_pool(self, stack):
        self.record(stack, ('CognitoUserPool', 'AWS::Cognito::UserPool', 'us-east-1_pool'))
        self.pools['us-east-1_pool'] = 'ACTIVE'
        return 'us-east-1_pool'

    def leave_parameter(self, stack):
        name = f"/honua/{stack['StackName']}/watchdog/state"
        self.record(stack, ('WatchdogState', 'AWS::SSM::Parameter', name))
        self.parameters[name] = CREATED
        return name

    def register(self, stack_name, role='service-role/HonuaGateFaultAgent', gate_tags=None):
        name = 'mi-1'
        tags = {**(GATE_TAGS if gate_tags is None else gate_tags), 'honua:stack-name': stack_name}
        self.nodes[name] = {'tags': tags, 'shown': {'InstanceId': name, 'IamRole': role, 'PingStatus': 'Online'}}
        self.activations[f'activation-of-{name}'] = {
            'ActivationId': f'activation-of-{name}', 'IamRole': role, 'Tags': pairs(tags)}
        return name

    def _describe_instance_information(self, args):
        kind, *by_tag = json.loads(option(args, '--filters'))
        assert kind == {'Key': 'ResourceType', 'Values': ['ManagedInstance']}
        return {'InstanceInformationList': [node['shown'] for node in self.nodes.values() if all(
            node['tags'].get(item['Key'].removeprefix('tag:')) in item['Values'] for item in by_tag)]}

    def _describe_activations(self, _args):
        return {'ActivationList': list(self.activations.values())}

    def writes(self):
        return [command for command in self.calls if command[1].startswith(WRITES)]

    def __call__(self, *command):
        self.calls.append(command)
        service, operation, *args = command
        if operation in self.failing:
            raise aws_refusal(operation, self.failing[operation])
        return getattr(self, f"_{operation.replace('-', '_')}")(args)

    def _get_caller_identity(self, _args):
        return {'Account': ACCOUNT}

    def _list_stacks(self, _args):
        return {'StackSummaries': [{key: value for key, value in stack.items() if key not in ('Tags', 'Parameters')}
                                   for stack in self.stacks]}

    def _describe_stacks(self, args):
        if not args:
            return {'Stacks': [stack for stack in self.stacks if stack['StackStatus'] != 'DELETE_COMPLETE']}
        return {'Stacks': [stack for stack in self.stacks if stack['StackId'] == option(args, '--stack-name')]}

    def _list_stack_resources(self, args):
        return {'StackResourceSummaries': self.resources[option(args, '--stack-name')]}

    def _get_template(self, args):
        return {'TemplateBody': self.templates.get(option(args, '--stack-name'), 'Resources: {}')}

    def _describe_db_snapshots(self, args):
        kind = option(args, '--snapshot-type')
        return {'DBSnapshots': [item for item in self.snapshots.values() if item['SnapshotType'] == kind]}

    def _delete_db_snapshot(self, args):
        del self.snapshots[option(args, '--db-snapshot-identifier')]
        return {}

    def _describe_db_instances(self, _args):
        return {'DBInstances': self.databases}

    def _list_backup_vaults(self, _args):
        return {'BackupVaultList': list(self.vaults.values())}

    def _list_recovery_points_by_backup_vault(self, args):
        return {'RecoveryPoints': self.points[option(args, '--backup-vault-name')]}

    def _list_tags(self, _args):
        return {'Tags': GATE_TAGS}

    def _delete_recovery_point(self, args):
        points = self.points[option(args, '--backup-vault-name')]
        points[:] = [item for item in points if item['RecoveryPointArn'] != option(args, '--recovery-point-arn')]
        return {}

    def _describe_recovery_point(self, args):
        for item in self.points[option(args, '--backup-vault-name')]:
            if item['RecoveryPointArn'] == option(args, '--recovery-point-arn'):
                return {'Status': 'EXPIRED'}
        raise aws_refusal('describe-recovery-point', 'ResourceNotFoundException')

    def _delete_backup_vault(self, args):
        del self.vaults[option(args, '--backup-vault-name')]
        return {}

    def _list_buckets(self, _args):
        return {'Buckets': [{'Name': name, 'CreationDate': item.get('created', CREATED)}
                            for name, item in self.buckets.items()]}

    def _get_bucket_tagging(self, args):
        tags = self.buckets[option(args, '--bucket')]['tags']
        if not tags:
            raise aws_refusal('get-bucket-tagging', 'NoSuchTagSet')
        return {'TagSet': pairs(tags)}

    def _get_object_lock_configuration(self, args):
        if option(args, '--bucket') not in self.locked_buckets:
            raise aws_refusal('get-object-lock-configuration', 'ObjectLockConfigurationNotFoundError')
        return {'ObjectLockConfiguration': {'ObjectLockEnabled': 'Enabled'}}

    def _get_bucket_encryption(self, args):
        item = self.buckets[option(args, '--bucket')]
        if item.get('unreadable'):
            raise aws_refusal('get-bucket-encryption', 'AccessDenied')
        return {'ServerSideEncryptionConfiguration': {'Rules': [
            {'ApplyServerSideEncryptionByDefault': {'KMSMasterKeyID': item['key']}}]}} if item['key'] else {}

    def _list_object_versions(self, args):
        return {'Versions': [{'Key': key, 'VersionId': '1', 'Size': 10}
                             for key in self.objects.get(option(args, '--bucket'), [])]}

    def _delete_objects(self, args):
        assert json.loads(option(args, '--delete'))['Objects']
        self.objects[option(args, '--bucket')] = []
        return {}

    def _delete_bucket(self, args):
        assert not self.objects.get(option(args, '--bucket'))
        del self.buckets[option(args, '--bucket')]
        return {}

    def _describe_log_groups(self, _args):
        created = int(dt.datetime.fromisoformat(CREATED).timestamp() * 1000)
        return {'logGroups': [{'logGroupName': name, 'creationTime': created, 'storedBytes': 7,
                               'arn': f'arn:logs:{name}:*'} for name in self.log_groups]}

    def _list_tags_for_resource(self, args):
        if '--resource-type' in args:
            return {'TagList': pairs(GATE_TAGS)}
        return {'tags': self.log_groups[option(args, '--resource-arn').removeprefix('arn:logs:')]}

    def _delete_log_group(self, args):
        del self.log_groups[option(args, '--log-group-name')]
        return {}

    def _describe_parameters(self, _args):
        return {'Parameters': [{'Name': name, 'LastModifiedDate': changed} for name, changed in self.parameters.items()]}

    def _delete_parameter(self, args):
        del self.parameters[option(args, '--name')]
        return {}

    def _describe_user_pool(self, args):
        if option(args, '--user-pool-id') not in self.pools:
            raise aws_refusal('describe-user-pool', 'ResourceNotFoundException')
        return {'UserPool': {'CreationDate': CREATED, 'UserPoolTags': GATE_TAGS}}

    def _update_user_pool(self, args):
        assert json.loads(option(args, '--user-pool-tags')) == GATE_TAGS
        self.pools[option(args, '--user-pool-id')] = option(args, '--deletion-protection')
        return {}

    def _delete_user_pool(self, args):
        assert self.pools.pop(option(args, '--user-pool-id')) == 'INACTIVE'
        return {}

    def _list_secrets(self, args):
        assert '--include-planned-deletion' in args
        return {'SecretList': list(self.secrets.values())}

    def _delete_secret(self, args):
        assert option(args, '--recovery-window-in-days') == '7'
        self.secrets[option(args, '--secret-id')]['DeletedDate'] = CREATED
        return {}

    def _describe_key(self, args):
        key = self.keys.get(option(args, '--key-id'))
        if key is None:
            raise aws_refusal('describe-key', 'NotFoundException')
        return {'KeyMetadata': {'KeyManager': 'CUSTOMER', 'KeyState': key['state'], 'CreationDate': CREATED}}

    def _list_resource_tags(self, args):
        return {'Tags': pairs(self.keys[option(args, '--key-id')]['tags'], 'Tag'), 'Truncated': False}

    def _list_aliases(self, _args):
        return {'Aliases': [{'AliasName': name, 'TargetKeyId': key} for name, key in self.aliases.items()]}

    def _schedule_key_deletion(self, args):
        assert option(args, '--pending-window-in-days') == '30'
        self.keys[option(args, '--key-id')]['state'] = 'PendingDeletion'
        return {}

    def _list_roles(self, _args):
        return {'Roles': [{'RoleName': name} for name in self.roles]}

    def _get_resources(self, _args):
        return {'ResourceTagMappingList': [{'ResourceARN': arn} for arn in self.tagged]}

    def _get_role(self, args):
        if option(args, '--role-name') not in self.roles:
            raise aws_refusal('get-role', 'NoSuchEntity')
        return {'Role': {'CreateDate': CREATED, 'Tags': self.roles[option(args, '--role-name')]}}

    def _list_role_policies(self, _args):
        return {'PolicyNames': ['inline']}

    def _list_attached_role_policies(self, _args):
        return {'AttachedPolicies': [{'PolicyArn': 'arn:policy'}]}

    def _delete_role_policy(self, _args):
        return {}

    _detach_role_policy = _delete_role_policy

    def _delete_role(self, args):
        del self.roles[option(args, '--role-name')]
        return {}

    def _describe_trails(self, _args):
        return {'trailList': self.trails}

    def _describe_configuration_recorders(self, _args):
        return {'ConfigurationRecorders': self.recorders}

    def _describe_delivery_channels(self, _args):
        return {'DeliveryChannels': self.channels}
