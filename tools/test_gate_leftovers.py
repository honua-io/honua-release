"""The rules that decide which leftover of a deleted gate stack may be deleted, and list mode."""
from __future__ import annotations

import pytest

import clean_gate_leftovers as tool
from gate_leftovers_fake import ACCOUNT, GATE, PROTECTED_STACK, FakeAccount, pairs, stack_id
from gate_leftovers_runs import Runs, leave_everything, pass_parameter


@pytest.fixture
def runs(tmp_path, monkeypatch):
    monkeypatch.setenv(tool.PROTECTED_VARIABLE, PROTECTED_STACK)
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    return Runs(FakeAccount(), tmp_path)


def test_list_is_the_default_and_changes_nothing(runs, capsys):
    names = leave_everything(runs.aws, runs.gate)

    runs.list()

    assert runs.code == 0
    assert runs.aws.writes() == []
    assert set(names.values()) < set(runs.items)
    snapshot = runs.items[names['rds-snapshot']]
    assert snapshot['resource_type'] == 'rds-snapshot'
    assert snapshot['size_bytes'] == 20 * 1024 ** 3
    assert snapshot['created'].startswith('2026-11-10T08:00')
    assert snapshot['owner_stack_ids'] == [runs.gate['StackId']]
    assert 'tagged HonuaGate=true' in snapshot['reason']
    printed = capsys.readouterr().out
    assert runs.sha256 in printed
    assert GATE not in printed and ACCOUNT not in printed


def test_a_key_of_a_snapshot_that_stays_is_kept(runs):
    key = runs.aws.leave_key(runs.gate)
    runs.aws.leave_snapshot(runs.aws.add_stack('other-stack'), key)

    assert runs.list().kept[key] == 'still in use'


@pytest.mark.parametrize('use', [
    lambda aws: aws.buckets.update(elsewhere={'tags': {}, 'key': 'arn:aws:kms:us-east-1:0:key/key-1'}),
    lambda aws: (aws.aliases.update({'alias/shared': 'key-1'}),
                 aws.buckets.update(elsewhere={'tags': {}, 'key': 'alias/shared'})),
    lambda aws: aws.databases.append({'DBInstanceIdentifier': 'restored', 'KmsKeyId': 'arn:kms:key/key-1'}),
    lambda aws: aws.channels.append({'name': 'default', 's3KmsKeyArn': 'arn:kms:key/key-1'}),
    lambda aws: aws.trails.append({'Name': 'audit', 'KmsKeyId': 'arn:kms:key/key-1'}),
], ids=['bucket', 'alias', 'restored database', 'config channel', 'trail'])
def test_a_key_that_anything_else_uses_is_kept(runs, use):
    key = runs.aws.leave_key(runs.gate)
    use(runs.aws)

    assert runs.list().kept[key] == 'still in use'


@pytest.mark.parametrize('encryption', [{'key': 'alias/of-another-account'}, {'key': None, 'unreadable': True}],
                         ids=['unknown alias', 'unreadable bucket'])
def test_a_bucket_whose_key_is_unknown_keeps_every_key_and_turns_the_run_red(runs, encryption):
    key = runs.aws.leave_key(runs.gate)
    runs.aws.buckets['elsewhere'] = {'tags': {}, **encryption}

    runs.list()

    assert runs.code == 1
    assert runs.kept[key] == 'could not be read'
    assert runs.details[key] == 's3-bucket elsewhere'


def test_the_keys_of_the_account_are_read_once_for_all_judgements(runs):
    for number in range(12):
        stack = runs.aws.add_stack(f'honua-gate-run-{number}')
        runs.aws.leave_key(stack, f'key-{number}')
        runs.aws.leave_bucket(stack)

    runs.list()

    assert len(runs.items) == 24
    assert sum(command[1] == 'get-bucket-encryption' for command in runs.aws.calls) == 12


def test_resources_of_a_stack_without_the_gate_prefix_are_kept(runs):
    other = runs.aws.add_stack('honua-r1')
    bucket, snapshot = runs.aws.leave_bucket(other), runs.aws.leave_snapshot(other)

    runs.list()

    assert runs.items == {}
    assert runs.kept[bucket] == runs.kept[snapshot] == 'a stack without the gate prefix made it'


BUCKET_READS = {'get-bucket-tagging', 'get-object-lock-configuration', 'list-object-versions'}


def test_nothing_is_read_of_a_bucket_whose_name_or_stack_is_refused(runs):
    foreign = runs.aws.leave_bucket(runs.aws.add_stack('honua-r1'))
    protected = 'honua-gate-tfstate'
    runs.aws.record(runs.gate, ('FilesBucket', 'AWS::S3::Bucket', protected))
    runs.aws.buckets[protected] = {'tags': {'HonuaGate': 'true'}, 'key': None}
    runs.aws.leave_key(runs.gate)
    runs.aws.failing.update(dict.fromkeys(BUCKET_READS, 'AccessDenied'))

    runs.list()

    assert runs.code == 0
    assert runs.kept[foreign] == 'a stack without the gate prefix made it' and runs.kept[protected] == 'protected'
    assert not BUCKET_READS & {command[1] for command in runs.aws.calls}


def test_only_a_bucket_that_becomes_a_candidate_is_measured(runs):
    candidate, untagged = runs.aws.leave_bucket(runs.gate), runs.aws.leave_bucket(runs.gate, 'Untagged', tags={})
    runs.aws.objects = {candidate: ['a', 'b'], untagged: ['c']}

    runs.list()

    assert runs.items[candidate]['size_bytes'] == 20
    assert [command[-1] for command in runs.aws.calls if command[1] == 'list-object-versions'] == [candidate]


def test_a_candidate_that_cannot_be_measured_turns_the_run_red(runs):
    bucket = runs.aws.leave_bucket(runs.gate)
    runs.aws.failing['list-object-versions'] = 'AccessDenied'

    runs.list()

    assert runs.code == 1 and runs.items == {}
    assert runs.kept[bucket] == 'could not be read'


def test_a_resource_that_two_stacks_recorded_needs_both_to_be_gate_stacks(runs):
    bucket = runs.aws.leave_bucket(runs.gate)
    runs.aws.record(runs.aws.add_stack('honua-r1'), ('FilesBucket', 'AWS::S3::Bucket', bucket))

    assert runs.list().kept[bucket] == 'a stack without the gate prefix made it'


def test_a_key_and_secrets_that_a_live_stack_borrowed_are_kept(runs):
    key, secret, other = runs.aws.leave_key(runs.gate), runs.aws.leave_secret(runs.gate), runs.aws.leave_secret(runs.gate, 'chain')
    pass_parameter(runs.aws, f'arn:first,{secret},{other}')
    runs.aws.stacks[0]['Parameters'].append(
        {'ParameterKey': 'CustomerKmsKeyArn', 'ParameterValue': f'arn:runs.aws:kms:us-east-1:{ACCOUNT}:key/{key}'})

    runs.list()

    assert runs.items == {}
    assert {runs.kept[name] for name in (key, secret, other)} == {'a live stack refers to it'}


@pytest.mark.parametrize('borrow', [
    lambda aws, name: aws.record(aws.stacks[0], ('Adopted', 'AWS::S3::Bucket', name), 'CREATE_COMPLETE'),
    lambda aws, name: aws.templates.update({PROTECTED_STACK: {'Resources': {'Copy': {'From': name}}}}),
], ids=['resource', 'template'])
def test_what_a_live_stack_names_anywhere_is_kept(runs, borrow):
    bucket = runs.aws.leave_bucket(runs.gate)
    borrow(runs.aws, bucket)

    assert runs.list().kept[bucket] == 'a live stack refers to it'


def test_a_live_stack_with_a_hidden_parameter_stops_the_list(runs, capsys):
    runs.aws.leave_bucket(runs.gate)
    pass_parameter(runs.aws, '****')

    assert tool.main(['--out-dir', str(runs.root)], runs.aws) == 1
    assert 'hides the value' in capsys.readouterr().out
    assert not runs.approved.exists()


@pytest.mark.parametrize(('change', 'reason'), [
    (lambda aws, stack: aws.add_stack(GATE, 'c3', 'CREATE_COMPLETE'), 'a live stack has the name of its stack'),
    (lambda aws, stack: aws.add_stack(GATE, 'c3', 'DELETE_FAILED'), 'a live stack has the name of its stack'),
    (lambda aws, stack: stack.update(Tags=[{'Key': 'keep', 'Value': ''}]), 'its stack is tagged keep'),
    (lambda aws, stack: stack.update(DeletionTime='2999-01-01T00:00:00+00:00'),
     'its stack was deleted less than 7 days ago'),
    (lambda aws, stack: stack.update(RootId=PROTECTED_STACK), 'the parent of its stack is not deleted'),
    (lambda aws, stack: aws.resources[stack['StackId']][0].update(LogicalResourceId='TemplateBucket'),
     'the record of its stack does not show a leftover'),
    (lambda aws, stack: aws.locked_buckets.update(aws.buckets), 'the bucket has Object Lock'),
    (lambda aws, stack: next(iter(aws.buckets.values())).update(tags={}), 'not tagged HonuaGate=true'),
    (lambda aws, stack: aws.trails.append({'Name': 'audit', 'S3BucketName': next(iter(aws.buckets))}), 'still in use'),
    (lambda aws, stack: aws.channels.append({'name': 'c', 's3BucketName': next(iter(aws.buckets))}), 'still in use'),
    (lambda aws, stack: aws.failing.update({'get-bucket-tagging': 'AccessDenied'}), 'could not be read'),
])
def test_each_rule_alone_keeps_a_bucket(runs, change, reason):
    bucket = runs.aws.leave_bucket(runs.gate)
    change(runs.aws, runs.gate)

    runs.list()

    assert runs.items == {}
    assert runs.kept[bucket] == reason


@pytest.mark.parametrize('name', [f'honua-gate-templates-{ACCOUNT}', 'honua-gate-tfstate', 'honua-audit-logs'])
def test_the_fixed_buckets_of_the_gate_are_never_listed(runs, name):
    runs.aws.record(runs.gate, ('FilesBucket', 'AWS::S3::Bucket', name))
    runs.aws.buckets[name] = {'tags': {'HonuaGate': 'true'}, 'key': None}

    assert runs.list().kept[name] == 'protected'


@pytest.mark.parametrize('entry', [stack_id(GATE), GATE, f'{GATE}-filesbucket-x1'])
def test_protected_configuration_keeps_a_stack_or_a_name(runs, monkeypatch, entry):
    bucket = runs.aws.leave_bucket(runs.gate)
    monkeypatch.setenv(tool.PROTECTED_VARIABLE, f'{PROTECTED_STACK} {entry}')

    assert runs.list().kept[bucket] in ('protected', 'its stack is protected')


@pytest.mark.parametrize('configured', ['', 'long-lived', stack_id('unknown')])
def test_the_tool_stops_without_a_protected_stack_it_can_find(runs, monkeypatch, configured):
    monkeypatch.setenv(tool.PROTECTED_VARIABLE, configured)

    assert tool.main(['--out-dir', str(runs.root)], runs.aws) == 1
    assert not runs.approved.exists()


def test_a_recorder_role_in_use_is_kept(runs):
    role = runs.aws.leave_role(runs.gate)
    runs.aws.recorders.append({'name': 'default', 'roleARN': f'arn:runs.aws:iam::{ACCOUNT}:role/{role}'})

    assert runs.list().kept[role] == 'still in use'


def test_service_log_groups_are_found_by_their_recorded_source(runs):
    runs.aws.leave_snapshot(runs.gate)
    runs.aws.record(runs.gate, ('Cluster', 'AWS::ECS::Cluster', 'honua-gate-cluster'), 'DELETE_COMPLETE')
    ours = {f'/aws/rds/instance/{GATE}-database-1/postgresql', '/aws/ecs/containerinsights/honua-gate-cluster/performance'}
    runs.aws.log_groups.update({name: {} for name in ours | {'/aws/rds/instance/honua-gate-other/postgresql'}})

    runs.list()

    assert {name for name, item in runs.items.items() if item['resource_type'] == 'service-log-group'} == ours
    assert runs.kept['/aws/rds/instance/honua-gate-other/postgresql'] == 'no deleted stack on record made it'


@pytest.mark.parametrize(('use', 'reason'), [
    (lambda aws, database: aws.databases.append({'DBInstanceIdentifier': database}), 'still in use'),
    (lambda aws, database: aws.record(aws.stacks[0], ('Db', 'AWS::RDS::DBInstance', database), 'IMPORT_COMPLETE'),
     'a live stack refers to it'),
    (lambda aws, database: aws.resources[stack_id(GATE)][0].update(ResourceStatus='DELETE_SKIPPED'),
     'the record of its stack does not show a leftover'),
], ids=['it exists', 'a live stack took it over', 'its stack kept it'])
def test_logs_and_snapshots_of_a_database_that_may_live_are_kept(runs, use, reason):
    snapshot, database = runs.aws.leave_snapshot(runs.gate), f'{GATE}-database-1'
    logs = f'/aws/rds/instance/{database}/postgresql'
    runs.aws.log_groups[logs] = {}
    use(runs.aws, database)

    runs.list()

    assert runs.items == {}
    assert runs.kept[logs] == runs.kept[snapshot] == reason


def test_a_kept_resource_of_another_type_is_reported(runs):
    runs.aws.record(runs.gate, ('Files', 'AWS::EFS::FileSystem', 'fs-1'))

    assert runs.list().kept == {'fs-1': 'this tool does not handle its type; it may still exist'}
    assert runs.details['fs-1'] == 'AWS::EFS::FileSystem'


def test_gate_named_resources_without_a_recorded_owner_are_only_reported(runs):
    snapshot = runs.aws.leave_snapshot(runs.aws.add_stack(GATE))
    bucket = runs.aws.leave_bucket(runs.aws.stacks[-1])
    runs.aws.resources[runs.aws.stacks[-1]['StackId']] = []

    runs.list()

    assert runs.items == {}
    assert runs.kept[snapshot] == runs.kept[bucket] == 'no deleted stack on record made it'


def test_what_cloudformation_forgot_is_reported_by_its_tag_or_name(runs):
    role = runs.aws.leave_role(runs.gate)
    runs.aws.resources[runs.gate['StackId']] = []
    key_arn, live_arn = 'arn:aws:kms:us-east-1:0:key/key-9', 'arn:aws:kms:us-east-1:0:key/key-live'
    runs.aws.tagged = [key_arn, live_arn]
    pass_parameter(runs.aws, live_arn)

    runs.list()

    assert runs.items == {}
    assert runs.kept == dict.fromkeys((role, key_arn), 'no deleted stack on record made it')


def test_a_resource_recorded_as_deleted_that_exists_is_reported(runs):
    bucket = runs.aws.leave_bucket(runs.gate)
    runs.aws.resources[runs.gate['StackId']][0]['ResourceStatus'] = 'DELETE_COMPLETE'

    assert runs.list().kept == {bucket: 'no deleted stack on record made it'}


def test_an_unreadable_listing_keeps_its_kind_and_every_key_and_turns_the_run_red(runs):
    bucket, key = runs.aws.leave_bucket(runs.gate), runs.aws.leave_key(runs.gate)
    runs.aws.failing['list-backup-vaults'] = 'AccessDenied'

    runs.list()

    assert runs.code == 1
    assert bucket in runs.items
    assert runs.kept[key] == 'could not be read'
    assert GATE not in runs.details[key]


def test_an_incomplete_listing_is_not_trusted(runs, monkeypatch):
    key = runs.aws.leave_key(runs.gate)
    monkeypatch.setattr(runs.aws, '_describe_trails', lambda _args: {'trailList': [], 'NextToken': 'more'}, raising=False)

    assert runs.list().kept[key] == 'could not be read'


def test_a_tag_other_than_true_is_not_the_gate_tag(runs):
    snapshot = runs.aws.leave_snapshot(runs.gate, tags={'HonuaGate': 'false'})
    assert runs.aws.snapshots[snapshot]['TagList'] == pairs({'HonuaGate': 'false'})

    assert runs.list().kept[snapshot] == 'not tagged HonuaGate=true'


def test_a_leftover_of_a_deleted_nested_stack_with_a_clean_root_is_listed(runs):
    nested = runs.aws.add_stack(f'{GATE}-nested', serial='a2', RootId=runs.gate['StackId'])
    bucket = runs.aws.leave_bucket(nested)
    runs.list()
    assert runs.code == 0 and bucket in runs.items and runs.kept == {}


@pytest.mark.parametrize('field', ['StackId', 'StackName'], ids=['protected-arn', 'protected-name'])
def test_protected_root_stack_keeps_a_nested_stack_leftover(runs, monkeypatch, field):
    nested = runs.aws.add_stack(f'{GATE}-nested', serial='a2', RootId=runs.gate['StackId'])
    key = runs.aws.leave_key(nested)
    monkeypatch.setenv(tool.PROTECTED_VARIABLE, f"{PROTECTED_STACK} {runs.gate[field]}")
    assert runs.list().kept[key] == 'its stack is protected' and runs.items == {}


@pytest.mark.parametrize(('change', 'reason'), [
    (lambda aws, root: root.update(Tags=[{'Key': 'keep', 'Value': ''}]), 'its stack is tagged keep'),
    (lambda aws, root: aws.add_stack(root['StackName'], 'c3', 'CREATE_COMPLETE'), 'a live stack has the name of its stack'),
    (lambda aws, root: aws.add_stack(root['StackName'], 'c3', 'DELETE_FAILED'), 'a live stack has the name of its stack'),
    (lambda aws, root: root.update(DeletionTime='2999-01-01T00:00:00+00:00'), 'its stack was deleted less than 7 days ago'),
], ids=['keep-tag', 'live-create', 'live-delete-failed', 'recent-root'])
def test_root_stack_rules_keep_a_nested_stack_leftover(runs, change, reason):
    nested = runs.aws.add_stack(f'{GATE}-nested', serial='a2', RootId=runs.gate['StackId'])
    key = runs.aws.leave_key(nested)
    change(runs.aws, runs.gate)
    assert runs.list().kept[key] == reason and runs.items == {}


def test_a_nested_stack_under_a_non_gate_root_stack_is_kept(runs):
    root = runs.aws.add_stack('honua-r1', serial='r1')
    nested = runs.aws.add_stack(f'{GATE}-nested', serial='a2', RootId=root['StackId'])
    bucket = runs.aws.leave_bucket(nested)
    assert runs.list().kept[bucket] == 'a stack without the gate prefix made it' and runs.items == {}


def test_delete_refuses_a_nested_stack_leftover_when_root_becomes_protected_or_kept(runs, monkeypatch):
    nested = runs.aws.add_stack(f'{GATE}-nested', serial='a2', RootId=runs.gate['StackId'])
    bucket = runs.aws.leave_bucket(nested)
    runs.list()
    assert bucket in runs.items

    monkeypatch.setenv(tool.PROTECTED_VARIABLE, f"{PROTECTED_STACK} {runs.gate['StackId']}")
    assert runs.delete('s3-bucket') == 1 and runs.results == {bucket: 'refused'} and runs.aws.writes() == []

    monkeypatch.setenv(tool.PROTECTED_VARIABLE, PROTECTED_STACK)
    runs.gate['Tags'] = [{'Key': 'keep', 'Value': ''}]
    assert runs.delete('s3-bucket') == 1 and runs.results == {bucket: 'refused'} and runs.aws.writes() == []


def test_intermediate_parent_stack_rules_keep_a_deeply_nested_leftover(runs):
    parent = runs.aws.add_stack(f'{GATE}-mid', serial='a2', RootId=runs.gate['StackId'],
                                Tags=[{'Key': 'keep', 'Value': ''}])
    leaf = runs.aws.add_stack(f'{GATE}-leaf', serial='a3', ParentId=parent['StackId'], RootId=runs.gate['StackId'])
    key = runs.aws.leave_key(leaf)
    assert runs.list().kept[key] == 'its stack is tagged keep' and runs.items == {}
