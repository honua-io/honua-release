"""What the search for a deleted stack's leftovers finds, accepts and refuses; never calls AWS."""
from __future__ import annotations

import pytest

from gate_lane_role_fake import STACK_NAME_TAG, as_gate_lane
from launch_stack_observations import ObservationError
from leftover_account_fake import (
    LeftoverAccount, bucket_arn, failed, key_arn, log_group_arn, secret_arn, snapshot_arn,
)
from stack_leftovers import UnreadableLeftovers, remaining_resources, require_documented

NAME = 'honua-gate-7'
STACK_ID = f'arn:aws:cloudformation:us-east-1:000000000000:stack/{NAME}/5f2c'
SIBLING_ID = f'arn:aws:cloudformation:us-east-1:000000000000:stack/{NAME}-src/7b4e'
NESTED_ID = f'arn:aws:cloudformation:us-east-1:000000000000:stack/{NAME}-Install-1/6a3d'
CREATED = '2026-12-20T10:00:00+00:00'
CREATED_MS = 1_797_760_800_000
LATER_MS = CREATED_MS + 60_000
EARLIER_MS = CREATED_MS - 60_000
LATER = '2026-12-20T11:00:00+00:00'
EARLIER = '2026-12-19T11:00:00+00:00'
OWNER_TAGS = {'HonuaGate': 'true', 'HonuaGateAttempt': 'run-7', 'HonuaGateOwner': 'token-7'}
DATABASE = f'{NAME}-database-1'
CLUSTER = f'{NAME}-Cluster-1'
SECRET = secret_arn('AdminSecret-abc')
TEMPLATE = {
    'FilesBucket': {'Type': 'AWS::S3::Bucket', 'DeletionPolicy': 'Retain', 'UpdateReplacePolicy': 'Retain'},
    'ScratchBucket': {'Type': 'AWS::S3::Bucket'},
    'ServerLogs': {'Type': 'AWS::Logs::LogGroup', 'DeletionPolicy': 'Retain'},
    'StackKey': {'Type': 'AWS::KMS::Key', 'DeletionPolicy': 'Retain'},
    'AdminSecret': {'Type': 'AWS::SecretsManager::Secret', 'DeletionPolicy': 'Retain'},
    'PreUpgradeSnapshot': {'Type': 'Custom::PreUpgradeSnapshot'},
    'Cluster': {'Type': 'AWS::ECS::Cluster', 'Properties': {
        'ClusterSettings': [{'Name': 'containerInsights', 'Value': 'enabled'}]}},
    'Database': {'Type': 'AWS::RDS::DBInstance', 'DeletionPolicy': 'Snapshot', 'Properties': {
        'EnableCloudwatchLogsExports': ['postgresql']}},
}


class DeletedStackAws:
    """A deleted stack's CloudFormation answers in front of the account it left things in."""

    def __init__(self, resources=(), names=(NAME,)):
        self.account = LeftoverAccount()
        self.names = names
        self.successor_created = None
        self.refused_stack = None
        self.refused_listing = False
        self.roots = {}
        self.resources = {STACK_ID: [
            {'LogicalResourceId': logical_id, 'ResourceType': TEMPLATE.get(logical_id, {}).get('Type', 'AWS::SNS::Topic'),
             'PhysicalResourceId': physical_id, 'ResourceStatus': status}
            for logical_id, physical_id, status in resources]}
        self.templates = {STACK_ID: TEMPLATE}
        self.calls = []

    def __call__(self, service, operation, *args):
        self.calls.append((service, operation, *args))
        if service != 'cloudformation':
            return self.account(service, operation, *args)
        if operation == 'list-stacks' and self.refused_listing:
            raise failed(service, operation, 'AccessDenied')
        if operation == 'list-stacks':
            ids = {stack_id.split('/')[1]: stack_id for stack_id in self.resources}
            created = [(name, ids.get(name, STACK_ID.replace(NAME, name)), CREATED) for name in self.names]
            later = [(NAME, f'{STACK_ID}-later', self.successor_created)] if self.successor_created else []
            return {'StackSummaries': [
                {'StackName': name, 'StackId': stack_id, 'StackStatus': 'DELETE_COMPLETE', 'CreationTime': time,
                 **({'RootId': self.roots[stack_id]} if stack_id in self.roots else {})}
                for name, stack_id, time in [*created, *later]]}
        stack_id = args[args.index('--stack-name') + 1]
        if operation == 'get-template':
            return {'TemplateBody': {'Resources': self.templates[stack_id]}}
        assert operation == 'list-stack-resources'
        if stack_id.split('/')[1] == self.refused_stack:
            raise failed(service, operation, 'Throttling')
        start = int(args[args.index('--next-token') + 1]) if '--next-token' in args else 0
        items = self.resources.get(stack_id, [])
        following = {'NextToken': str(start + 1)} if start + 1 < len(items) else {}
        return {'StackResourceSummaries': items[start:start + 1], **following}


def look(aws, tags=None):
    return remaining_resources(as_gate_lane(aws), {
        'StackId': STACK_ID, 'StackName': NAME, 'CreationTime': CREATED,
        'Tags': [{'Key': key, 'Value': value} for key, value in (tags or OWNER_TAGS).items()]})


def found(aws):
    return {(entry['type'].split('::')[-1], entry['logicalId'], entry.get('name')): (entry['state'], entry['accepted'])
            for entry in look(aws)}


def stack_tags(logical_id, stack_id=STACK_ID):
    return {'aws:cloudformation:stack-id': stack_id, 'aws:cloudformation:logical-id': logical_id}


def test_a_stack_that_left_nothing_has_no_entry():
    assert look(DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])) == []


def test_everything_the_template_keeps_is_listed_by_type_and_logical_id_and_accepted():
    aws = DeletedStackAws([
        ('Topic', 'topic', 'DELETE_COMPLETE'), ('FilesBucket', f'{NAME}-filesbucket-1', 'DELETE_SKIPPED'),
        ('ServerLogs', f'/honua/{NAME}/5f2c/server', 'DELETE_SKIPPED'), ('StackKey', 'key-1', 'DELETE_SKIPPED'),
        ('AdminSecret', SECRET, 'DELETE_SKIPPED'), ('Database', DATABASE, 'DELETE_COMPLETE'),
        ('Cluster', CLUSTER, 'DELETE_COMPLETE')])
    aws.account.buckets = {'unrelated': EARLIER, f'{NAME}-filesbucket-1': LATER}
    insights, exports = f'/aws/ecs/containerinsights/{CLUSTER}/performance', f'/aws/rds/instance/{DATABASE}/postgresql'
    aws.account.log_groups = {f'/honua/{NAME}/5f2c/server': LATER_MS, insights: LATER_MS, exports: LATER_MS}
    aws.account.keys, aws.account.secrets = {'key-1': 'Enabled'}, {SECRET: {}}
    aws.account.add_snapshot('final', DATABASE, LATER)
    aws.account.tagged = {bucket_arn(f'{NAME}-filesbucket-1'): stack_tags('FilesBucket'),
                          SECRET: stack_tags('AdminSecret'), key_arn('key-1'): OWNER_TAGS}
    assert found(aws) == {
        ('Bucket', 'FilesBucket', None): ('kept', True), ('LogGroup', 'ServerLogs', None): ('kept', True),
        ('Key', 'StackKey', None): ('kept', True), ('Secret', 'AdminSecret', None): ('kept', True),
        ('LogGroup', 'Cluster', insights): ('kept', True), ('LogGroup', 'Database', exports): ('kept', True),
        ('DBSnapshot', 'Database', 'final'): ('kept', True)}
    remaining = look(aws)
    require_documented(remaining)
    assert '000000000000' not in str(remaining)


def test_a_skipped_resource_the_template_does_not_keep_is_refused_by_name():
    aws = DeletedStackAws([('ScratchBucket', f'{NAME}-scratch-1', 'DELETE_SKIPPED')])
    aws.account.buckets = {f'{NAME}-scratch-1': LATER}
    with pytest.raises(ObservationError, match='AWS::S3::Bucket ScratchBucket'):
        require_documented(look(aws))


def test_only_the_final_and_pre_upgrade_snapshots_are_documented():
    aws = DeletedStackAws([('Database', DATABASE, 'DELETE_COMPLETE')])
    for name, created in (('by-hand', EARLIER), ('final', LATER), (f'{DATABASE}-pre-upgrade-1', LATER)):
        aws.account.add_snapshot(name, DATABASE, created)
    aws.account.add_snapshot('other', 'honua-gate-70-database-1', LATER)
    assert {name: accepted for (_, _, name), (_, accepted) in found(aws).items()} == {
        'by-hand': False, 'final': True, f'{DATABASE}-pre-upgrade-1': True}


def test_a_key_or_secret_in_its_waiting_period_is_reported_as_scheduled():
    aws = DeletedStackAws([('StackKey', 'key-1', 'DELETE_COMPLETE'), ('AdminSecret', SECRET, 'DELETE_SKIPPED')])
    aws.account.keys, aws.account.secrets = {'key-1': 'PendingDeletion'}, {SECRET: {'DeletedDate': LATER}}
    assert found(aws) == {('Key', 'StackKey', None): ('scheduled for deletion', True),
                          ('Secret', 'AdminSecret', None): ('scheduled for deletion', True)}


def test_a_deletion_that_failed_is_not_excused_by_a_waiting_period():
    aws = DeletedStackAws([('StackKey', 'key-1', 'DELETE_FAILED')])
    aws.account.keys = {'key-1': 'PendingDeletion'}
    assert found(aws) == {('Key', 'StackKey', None): ('scheduled for deletion', False)}


def test_a_key_or_secret_an_update_removed_may_wait_for_its_deletion():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    aws.account.keys, aws.account.secrets = {'key-0': 'PendingDeletion'}, {SECRET: {'DeletedDate': LATER}}
    aws.account.tagged = {key_arn('key-0'): OWNER_TAGS, SECRET: stack_tags('AdminSecret')}
    assert set(found(aws).values()) == {('scheduled for deletion', True)}


def test_a_key_made_before_an_update_changed_the_stacks_other_tags_is_found():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    aws.account.keys, aws.account.tagged = {'key-0': 'Enabled'}, {key_arn('key-0'): OWNER_TAGS}
    assert [entry['name'] for entry in look(aws, tags={**OWNER_TAGS, 'Release': 'next'})] == ['key-0']


def test_a_tagged_resource_of_an_unexpected_type_is_named_as_unreadable():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    aws.account.tagged = {'arn:aws:rds:us-east-1:000000000000:cluster:other': stack_tags('Database')}
    with pytest.raises(UnreadableLeftovers, match='unexpected type'):
        look(aws)


@pytest.mark.parametrize('missing', ['LogicalResourceId', 'ResourceStatus'])
def test_a_listed_resource_without_its_id_or_status_is_named_as_unreadable(missing):
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    del aws.resources[STACK_ID][0][missing]
    with pytest.raises(UnreadableLeftovers, match='no logical id or status'):
        look(aws)


def test_a_key_or_secret_reported_deleted_but_still_there_is_refused():
    aws = DeletedStackAws([('StackKey', 'key-1', 'DELETE_COMPLETE'), ('AdminSecret', SECRET, 'DELETE_COMPLETE')])
    aws.account.keys, aws.account.secrets = {'key-1': 'Enabled'}, {SECRET: {}}
    assert set(found(aws).values()) == {('kept', False)}


def test_a_resource_an_update_replaced_is_found_by_its_tags():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    old_bucket, old_secret = f'{NAME}-filesbucket-0', secret_arn('AdminSecret-old')
    aws.account.buckets, aws.account.secrets = {old_bucket: LATER}, {old_secret: {}}
    aws.account.keys = {'key-0': 'Enabled', 'sibling': 'Enabled'}
    aws.account.tagged = {
        bucket_arn(old_bucket): stack_tags('FilesBucket'), old_secret: stack_tags('AdminSecret'),
        key_arn('key-0'): OWNER_TAGS, key_arn('sibling'): {**OWNER_TAGS, 'HonuaGateOwner': 'token-8'},
        bucket_arn('gone'): stack_tags('FilesBucket'), log_group_arn('/gone'): stack_tags('ServerLogs'),
        snapshot_arn(f'{NAME}-gone'): stack_tags('Database'), snapshot_arn('rds:automated'): stack_tags('Database'),
        bucket_arn('other'): stack_tags('FilesBucket', NESTED_ID)}
    assert found(aws) == {('Bucket', 'FilesBucket', old_bucket): ('kept', True),
                          ('Secret', 'AdminSecret', 'AdminSecret-old'): ('kept', False),
                          ('Key', None, 'key-0'): ('kept', False)}


@pytest.mark.parametrize('status', ['DELETE_COMPLETE', 'CREATE_COMPLETE'])
def test_the_key_of_another_stack_with_the_same_tags_is_not_this_stacks(status):
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')], names=(NAME, f'{NAME}-src'))
    aws.resources[SIBLING_ID] = [
        {'LogicalResourceId': 'Topic', 'ResourceType': 'AWS::SNS::Topic', 'ResourceStatus': status},
        {'LogicalResourceId': 'StackKey', 'ResourceType': 'AWS::KMS::Key', 'PhysicalResourceId': 'key-src',
         'ResourceStatus': status}]
    aws.account.keys = {'key-src': 'PendingDeletion', 'key-replaced': 'Enabled'}
    aws.account.tagged = {key_arn('key-src'): OWNER_TAGS, key_arn('key-replaced'): OWNER_TAGS}
    assert found(aws) == {('Key', None, 'key-replaced'): ('kept', False)}


def test_a_tagged_key_is_unreadable_when_another_stacks_resources_are():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')], names=(NAME, 'honua-gate-8'))
    aws.refused_stack = 'honua-gate-8'
    aws.account.keys, aws.account.tagged = {'key-0': 'Enabled'}, {key_arn('key-0'): OWNER_TAGS}
    with pytest.raises(UnreadableLeftovers, match='resources of honua-gate-8'):
        look(aws)


def test_a_listed_key_or_secret_that_is_gone_is_not_listed():
    aws = DeletedStackAws([('StackKey', 'key-1', 'DELETE_SKIPPED'), ('AdminSecret', SECRET, 'DELETE_SKIPPED')])
    assert look(aws) == []


def test_a_secret_tagged_with_a_gate_stack_name_is_read_as_the_lane_role():
    aws = DeletedStackAws([('AdminSecret', SECRET, 'DELETE_SKIPPED')])
    aws.account.secrets = {SECRET: {'Tags': [{'Key': STACK_NAME_TAG, 'Value': NAME}]}}
    assert found(aws) == {('Secret', 'AdminSecret', None): ('kept', True)}


def test_names_find_what_was_made_outside_the_stack_but_nothing_of_another_stack():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')], names=(NAME, f'{NAME}-tap', f'{NAME}3'))
    aws.account.buckets = {f'{NAME}-stray': LATER, f'{NAME}-tap-files': LATER, f'{NAME}3-files': LATER,
                           f'{NAME}-of-an-earlier-stack': EARLIER}
    aws.account.log_groups = {
        f'/aws/lambda/{NAME}-late': LATER_MS, f'/aws/lambda/{NAME}-tap-late': LATER_MS, f'/honua/{NAME}3/x': LATER_MS,
        f'aws-waf-logs-{NAME}': LATER_MS, f'aws-waf-logs-{NAME}3': LATER_MS, f'/honua/{NAME}/old': EARLIER_MS}
    assert found(aws) == {
        ('Bucket', None, f'{NAME}-stray'): ('kept', False), ('LogGroup', None, f'/aws/lambda/{NAME}-late'): ('kept', False),
        ('LogGroup', None, f'aws-waf-logs-{NAME}'): ('kept', False)}


def test_a_longer_name_that_no_listed_stack_explains_is_still_not_this_stack():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    aws.account.buckets = {f'{NAME}3-files': LATER}
    aws.account.log_groups = {f'/honua/{NAME}3/x': LATER_MS}
    assert look(aws) == []


def test_what_a_later_stack_of_the_same_name_holds_is_not_this_stacks():
    aws = DeletedStackAws([('FlowLogs', f'/honua/{NAME}/vpc-flow', 'DELETE_COMPLETE'),
                           ('WafLogs', f'aws-waf-logs-{NAME}', 'DELETE_COMPLETE')])
    for item in aws.resources[STACK_ID]:
        item['ResourceType'] = 'AWS::Logs::LogGroup'
    aws.successor_created = LATER
    after = LATER_MS + 3_600_000
    aws.account.buckets = {f'{NAME}-files-of-the-later-stack': '2026-12-20T11:05:00+00:00', f'{NAME}-own': '2026-12-20T10:30:00+00:00'}
    aws.account.log_groups = {f'/honua/{NAME}/vpc-flow': after, f'aws-waf-logs-{NAME}': LATER_MS}
    assert found(aws) == {('Bucket', None, f'{NAME}-own'): ('kept', False), ('LogGroup', 'WafLogs', None): ('kept', False)}


def test_the_snapshot_of_a_replaced_database_is_documented_by_its_replace_policy():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    aws.account.add_snapshot(f'{NAME}-replaced', f'{NAME}-database-0', LATER)
    aws.account.tagged = {snapshot_arn(f'{NAME}-replaced'): stack_tags('Database')}
    assert found(aws) == {('DBSnapshot', 'Database', f'{NAME}-replaced'): ('kept', False)}
    replacing = {**TEMPLATE['Database'], 'UpdateReplacePolicy': 'Snapshot'}
    aws.templates[STACK_ID] = {**TEMPLATE, 'Database': replacing}
    assert found(aws) == {('DBSnapshot', 'Database', f'{NAME}-replaced'): ('kept', True)}


def test_backup_snapshots_are_documented_by_a_kept_vault_and_automated_ones_leave_with_the_database():
    aws = DeletedStackAws([('Vault', 'vault', 'DELETE_SKIPPED')])
    aws.resources[STACK_ID][0]['ResourceType'] = 'AWS::Backup::BackupVault'
    aws.templates[STACK_ID] = {**TEMPLATE, 'Vault': {'Type': 'AWS::Backup::BackupVault', 'DeletionPolicy': 'Retain'}}
    aws.account.tagged = {snapshot_arn('awsbackup:job-1'): stack_tags('Database'),
                          snapshot_arn('rds:automated'): stack_tags('Database')}
    assert found(aws) == {('BackupVault', 'Vault', None): ('kept', True), ('DBSnapshot', 'Database', 'job-1'): ('kept', True)}
    aws.resources[STACK_ID][0]['ResourceStatus'] = 'DELETE_COMPLETE'
    assert found(aws) == {('DBSnapshot', 'Database', 'job-1'): ('kept', False)}


def test_a_skipped_bucket_or_log_group_that_is_gone_is_not_listed():
    aws = DeletedStackAws([('FilesBucket', 'files', 'DELETE_SKIPPED'), ('ServerLogs', '/honua/logs', 'DELETE_SKIPPED')])
    assert look(aws) == []


def test_a_service_log_group_of_a_feature_the_template_does_not_switch_on_is_refused():
    aws = DeletedStackAws([('Cluster', 'shortened-cluster', 'DELETE_COMPLETE')])
    aws.templates[STACK_ID] = {'Cluster': {'Type': 'AWS::ECS::Cluster'}}
    group = '/aws/ecs/containerinsights/shortened-cluster/performance'
    aws.account.log_groups = {group: LATER_MS}
    assert found(aws) == {('LogGroup', None, group): ('kept', False)}


def test_a_nested_stack_is_searched_with_its_own_template():
    aws = DeletedStackAws([('Install', NESTED_ID, 'DELETE_COMPLETE')], names=(NAME, f'{NAME}-Install-1'))
    aws.resources[STACK_ID][0]['ResourceType'] = 'AWS::CloudFormation::Stack'
    aws.resources[NESTED_ID] = [{'LogicalResourceId': 'Files', 'ResourceType': 'AWS::S3::Bucket',
                                 'PhysicalResourceId': 'files', 'ResourceStatus': 'DELETE_SKIPPED'}]
    aws.account.buckets = {'files': LATER}
    aws.templates[NESTED_ID] = {'Files': {'Type': 'AWS::S3::Bucket', 'DeletionPolicy': 'Retain'}}
    assert found(aws) == {('Bucket', 'Files', None): ('kept', True)}


def test_a_nested_stack_that_an_earlier_update_removed_is_still_searched():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')], names=(NAME, f'{NAME}-Install-1'))
    aws.roots = {NESTED_ID: STACK_ID}
    aws.resources[NESTED_ID] = [{'LogicalResourceId': 'Files', 'ResourceType': 'AWS::S3::Bucket',
                                 'PhysicalResourceId': f'{NAME}-Install-1-files', 'ResourceStatus': 'DELETE_SKIPPED'}]
    aws.templates[NESTED_ID] = {'Files': {'Type': 'AWS::S3::Bucket', 'DeletionPolicy': 'Retain'}}
    aws.account.buckets = {f'{NAME}-Install-1-files': LATER}
    assert found(aws) == {('Bucket', 'Files', None): ('kept', True)}


def test_the_resources_of_another_stack_are_listed_once_for_all_tagged_keys():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')], names=(NAME, f'{NAME}-src'))
    aws.resources[SIBLING_ID] = []
    aws.account.keys = {'key-1': 'Enabled', 'key-2': 'Enabled', 'key-3': 'Enabled'}
    aws.account.tagged = {key_arn(key): OWNER_TAGS for key in aws.account.keys}
    assert len(look(aws)) == 3
    listings = [call for call in aws.calls if call[1] == 'list-stack-resources' and SIBLING_ID in call]
    assert len(listings) == 1


def test_a_refused_stack_listing_is_named_as_unreadable():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    aws.refused_listing = True
    with pytest.raises(UnreadableLeftovers, match='gate stack names .*AccessDenied'):
        look(aws)


@pytest.mark.parametrize('operation,answer,reason', [
    ('kms describe-key', {'KeyMetadata': {'KeyId': 'key-1'}}, 'no key state'),
    ('secretsmanager describe-secret', {'Name': 'AdminSecret'}, 'no secret')])
def test_a_key_or_secret_answer_without_its_state_is_named_as_unreadable(operation, answer, reason):
    aws = DeletedStackAws([('StackKey', 'key-1', 'DELETE_SKIPPED'), ('AdminSecret', SECRET, 'DELETE_SKIPPED')])
    aws.account.keys, aws.account.secrets = {'key-1': 'Enabled'}, {SECRET: {}}
    aws.account._answers[tuple(operation.split())] = lambda _args: answer
    with pytest.raises(UnreadableLeftovers, match=reason):
        look(aws)


def test_the_keys_of_a_stack_without_the_tag_of_its_run_are_not_searched():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    with pytest.raises(UnreadableLeftovers, match='carries no tag of its run'):
        look(aws, tags={'HonuaGate': 'true'})


@pytest.mark.parametrize('code', ['AccessDenied', 'ThrottlingException', 'InternalError'])
@pytest.mark.parametrize('operation,subject', [
    ('list-buckets', 'buckets'), ('describe-log-groups', 'log groups'), ('describe-db-snapshots', 'snapshots of Database'),
    ('describe-key', 'AWS::KMS::Key StackKey'), ('describe-secret', 'AWS::SecretsManager::Secret AdminSecret'),
    ('get-resources', 'resources tagged with the stack id')])
def test_a_read_that_fails_is_never_nothing_left_and_is_named(operation, subject, code):
    aws = DeletedStackAws([('StackKey', 'key-1', 'DELETE_COMPLETE'), ('AdminSecret', SECRET, 'DELETE_COMPLETE'),
                           ('Database', DATABASE, 'DELETE_COMPLETE')])
    aws.account.errors = {operation: code}
    with pytest.raises(UnreadableLeftovers) as raised:
        look(aws)
    assert subject in str(raised.value) and code in str(raised.value)


def test_every_unreadable_part_is_named_at_once():
    aws = DeletedStackAws([('StackKey', 'key-1', 'DELETE_COMPLETE')])
    aws.account.errors = {'describe-key': 'AccessDenied', 'list-buckets': 'AccessDenied'}
    with pytest.raises(UnreadableLeftovers, match='buckets .*StackKey'):
        look(aws)


@pytest.mark.parametrize('item', [{}, 'text', None])
@pytest.mark.parametrize('listing,subject', [
    ('s3api list-buckets Buckets', 'buckets'), ('logs describe-log-groups logGroups', 'log groups'),
    ('resourcegroupstaggingapi get-resources ResourceTagMappingList', 'resources tagged with the stack id'),
    ('rds describe-db-snapshots DBSnapshots', 'snapshots of Database')])
def test_a_malformed_item_is_named_as_unreadable(item, listing, subject):
    service, operation, key = listing.split()
    aws = DeletedStackAws([('Database', DATABASE, 'DELETE_COMPLETE')])
    aws.account._answers[service, operation] = lambda _args: {key: [item]}
    with pytest.raises(UnreadableLeftovers, match=subject):
        look(aws)


def test_an_unlisted_answer_is_not_an_empty_one():
    aws = DeletedStackAws([('Topic', 'topic', 'DELETE_COMPLETE')])
    aws.account._answers['s3api', 'list-buckets'] = lambda _args: {}
    with pytest.raises(UnreadableLeftovers, match='returned no Buckets'):
        look(aws)


def test_the_search_only_reads():
    aws = DeletedStackAws([('Database', DATABASE, 'DELETE_COMPLETE')])
    look(aws)
    assert all(call[1].startswith(('list-', 'describe-', 'get-')) for call in aws.calls)
