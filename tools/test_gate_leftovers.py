"""The rules that decide what a deleted gate stack left may be deleted, and the two modes of the tool."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import clean_gate_leftovers as tool
from gate_leftovers.kinds import KINDS
from gate_leftovers.records import digest
from gate_leftovers_fake import ACCOUNT, GATE, PROTECTED_STACK, FakeAccount, pairs, stack_id

WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/clean-gate-leftovers.yml'
RESTORED_SECRETS = 'RestoreSecretArns'


@pytest.fixture(autouse=True)
def protected_configuration(monkeypatch):
    monkeypatch.setenv(tool.PROTECTED_VARIABLE, PROTECTED_STACK)
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)


@pytest.fixture
def aws():
    return FakeAccount()


@pytest.fixture
def gate(aws):
    return aws.add_stack(GATE)


class Runs:
    """Runs the tool the way the workflow does and reads the private files it writes."""

    def __init__(self, aws, root):
        self.aws, self.root = aws, root
        self.approved = root / 'candidates.json'

    def list(self):
        self.code = tool.main(['--out-dir', str(self.root)], self.aws)
        self.items = {item['identifier']: item for item in json.loads(self.approved.read_text())['items']}
        kept = json.loads((self.root / 'kept.json').read_text())['kept']
        self.kept = {item['identifier']: item['reason'] for item in kept}
        self.details = {item['identifier']: item['detail'] for item in kept}
        self.sha256 = digest(self.approved.read_bytes())
        return self

    def delete(self, kind, *extra, sha256=None):
        out = self.root / 'delete'
        code = tool.main(['--out-dir', str(out), 'delete', '--approved-list', str(self.approved),
                          '--approved-sha256', sha256 or self.sha256, '--resource-type', kind, *extra], self.aws)
        outcomes = out / 'outcomes.json'
        self.results = {item['item']['identifier']: item['result']
                        for item in json.loads(outcomes.read_text())['outcomes']} if outcomes.exists() else {}
        return code


@pytest.fixture
def runs(aws, tmp_path):
    return Runs(aws, tmp_path)


def pass_parameter(aws, value, key=RESTORED_SECRETS):
    """Give the long-lived stack, whose name has no gate prefix, this parameter."""
    aws.stacks[0]['Parameters'] = [{'ParameterKey': key, 'ParameterValue': value}]


def leave_everything(aws, stack):
    return {
        'rds-snapshot': aws.leave_snapshot(stack), 'backup-vault': aws.leave_vault(stack),
        's3-bucket': aws.leave_bucket(stack), 'log-group': aws.leave_log_group(stack),
        'ssm-parameter': aws.leave_parameter(stack), 'cognito-user-pool': aws.leave_pool(stack),
        'secret': aws.leave_secret(stack), 'kms-key': aws.leave_key(stack), 'iam-role': aws.leave_role(stack)}


def test_list_is_the_default_and_changes_nothing(aws, gate, runs, capsys):
    names = leave_everything(aws, gate)

    runs.list()

    assert runs.code == 0
    assert aws.writes() == []
    assert set(names.values()) < set(runs.items)
    snapshot = runs.items[names['rds-snapshot']]
    assert snapshot['resource_type'] == 'rds-snapshot'
    assert snapshot['size_bytes'] == 20 * 1024 ** 3
    assert snapshot['created'].startswith('2026-11-10T08:00')
    assert snapshot['owner_stack_ids'] == [gate['StackId']]
    assert 'tagged HonuaGate=true' in snapshot['reason']
    printed = capsys.readouterr().out
    assert runs.sha256 in printed
    assert GATE not in printed and ACCOUNT not in printed


def test_everything_goes_in_order_from_one_approved_list(aws, gate, runs):
    names = leave_everything(aws, gate)
    runs.list()

    for kind in KINDS:
        if kind == 'kms-key':
            assert runs.delete(kind) == 1, 'the secret is still in its recovery window'
            aws.secrets.clear()
        assert runs.delete(kind) == 0

    assert not (aws.snapshots or aws.vaults or aws.buckets or aws.log_groups or aws.parameters or aws.pools
                or aws.roles)
    assert aws.keys[names['kms-key']]['state'] == 'PendingDeletion'


def test_a_key_waits_for_the_snapshot_it_encrypts(aws, gate, runs):
    key = aws.leave_key(gate)
    snapshot = aws.leave_snapshot(gate, key)
    runs.list()
    assert runs.items[key]['waits_for'] == [f'rds-snapshot {snapshot}']

    assert runs.delete('kms-key') == 1
    assert runs.results == {key: 'refused'}
    assert aws.writes() == []

    assert runs.delete('rds-snapshot') == 0
    assert runs.delete('kms-key') == 0
    assert aws.keys[key]['state'] == 'PendingDeletion'


def test_a_key_of_a_snapshot_that_stays_is_kept(aws, gate, runs):
    key = aws.leave_key(gate)
    aws.leave_snapshot(aws.add_stack('other-stack'), key)

    assert runs.list().kept[key] == 'still in use'


@pytest.mark.parametrize('use', [
    lambda aws: aws.buckets.update(elsewhere={'tags': {}, 'key': 'arn:aws:kms:us-east-1:0:key/key-1'}),
    lambda aws: (aws.aliases.update({'alias/shared': 'key-1'}),
                 aws.buckets.update(elsewhere={'tags': {}, 'key': 'alias/shared'})),
    lambda aws: aws.buckets.update(elsewhere={'tags': {}, 'key': 'alias/of-another-account'}),
    lambda aws: aws.buckets.update(elsewhere={'tags': {}, 'key': None, 'unreadable': True}),
    lambda aws: aws.databases.append({'DBInstanceIdentifier': 'restored', 'KmsKeyId': 'arn:kms:key/key-1'}),
    lambda aws: aws.channels.append({'name': 'default', 's3KmsKeyArn': 'arn:kms:key/key-1'}),
    lambda aws: aws.trails.append({'Name': 'audit', 'KmsKeyId': 'arn:kms:key/key-1'}),
], ids=['bucket', 'alias', 'unknown alias', 'unreadable bucket', 'restored database', 'config channel', 'trail'])
def test_a_key_that_anything_else_uses_is_kept(aws, gate, runs, use):
    key = aws.leave_key(gate)
    use(aws)

    assert runs.list().kept[key] == 'still in use'


def test_resources_of_a_stack_without_the_gate_prefix_are_kept(aws, runs):
    other = aws.add_stack('honua-r1')
    bucket, snapshot = aws.leave_bucket(other), aws.leave_snapshot(other)

    runs.list()

    assert runs.items == {}
    assert runs.kept[bucket] == runs.kept[snapshot] == 'a stack without the gate prefix made it'


def test_a_resource_that_two_stacks_recorded_needs_both_to_be_gate_stacks(aws, gate, runs):
    bucket = aws.leave_bucket(gate)
    aws.record(aws.add_stack('honua-r1'), 'FilesBucket', ('AWS::S3::Bucket', bucket))

    assert runs.list().kept[bucket] == 'a stack without the gate prefix made it'


def test_a_key_and_secrets_that_a_live_stack_borrowed_are_kept(aws, gate, runs):
    key, secret, other = aws.leave_key(gate), aws.leave_secret(gate), aws.leave_secret(gate, 'chain')
    pass_parameter(aws, f'arn:first,{secret},{other}')
    aws.stacks[0]['Parameters'].append(
        {'ParameterKey': 'CustomerKmsKeyArn', 'ParameterValue': f'arn:aws:kms:us-east-1:{ACCOUNT}:key/{key}'})

    runs.list()

    assert runs.items == {}
    assert {runs.kept[name] for name in (key, secret, other)} == {'a live stack refers to it'}


@pytest.mark.parametrize('borrow', [
    lambda aws, name: aws.record(aws.stacks[0], 'Adopted', ('AWS::S3::Bucket', name), 'CREATE_COMPLETE'),
    lambda aws, name: aws.templates.update({PROTECTED_STACK: {'Resources': {'Copy': {'From': name}}}}),
], ids=['resource', 'template'])
def test_what_a_live_stack_names_anywhere_is_kept(aws, gate, runs, borrow):
    bucket = aws.leave_bucket(gate)
    borrow(aws, bucket)

    assert runs.list().kept[bucket] == 'a live stack refers to it'


def test_a_live_stack_with_a_hidden_parameter_stops_the_list(aws, gate, runs, capsys):
    aws.leave_bucket(gate)
    pass_parameter(aws, '****')

    assert tool.main(['--out-dir', str(runs.root)], aws) == 1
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
     'its stack did not leave it behind'),
    (lambda aws, stack: aws.locked_buckets.update(aws.buckets), 'the bucket has Object Lock'),
    (lambda aws, stack: next(iter(aws.buckets.values())).update(tags={}), 'not tagged HonuaGate=true'),
    (lambda aws, stack: aws.trails.append({'Name': 'audit', 'S3BucketName': next(iter(aws.buckets))}), 'still in use'),
    (lambda aws, stack: aws.channels.append({'name': 'c', 's3BucketName': next(iter(aws.buckets))}), 'still in use'),
    (lambda aws, stack: aws.failing.update({'get-bucket-tagging': 'AccessDenied'}), 'could not be read'),
])
def test_each_rule_alone_keeps_a_bucket(aws, gate, runs, change, reason):
    bucket = aws.leave_bucket(gate)
    change(aws, gate)

    runs.list()

    assert runs.items == {}
    assert runs.kept[bucket] == reason


@pytest.mark.parametrize('name', [f'honua-gate-templates-{ACCOUNT}', 'honua-gate-tfstate', 'honua-audit-logs'])
def test_the_fixed_buckets_of_the_gate_are_never_listed(aws, gate, runs, name):
    aws.record(gate, 'FilesBucket', ('AWS::S3::Bucket', name))
    aws.buckets[name] = {'tags': {'HonuaGate': 'true'}, 'key': None}

    assert runs.list().kept[name] == 'protected'


@pytest.mark.parametrize('entry', [stack_id(GATE), GATE, f'{GATE}-filesbucket-x1'])
def test_protected_configuration_keeps_a_stack_or_a_name(aws, gate, runs, monkeypatch, entry):
    bucket = aws.leave_bucket(gate)
    monkeypatch.setenv(tool.PROTECTED_VARIABLE, f'{PROTECTED_STACK} {entry}')

    assert runs.list().kept[bucket] in ('protected', 'its stack is protected')


@pytest.mark.parametrize('configured', ['', 'long-lived', stack_id('unknown')])
def test_the_tool_stops_without_a_protected_stack_it_can_find(aws, runs, monkeypatch, configured):
    monkeypatch.setenv(tool.PROTECTED_VARIABLE, configured)

    assert tool.main(['--out-dir', str(runs.root)], aws) == 1
    assert not runs.approved.exists()


def test_a_recorder_role_in_use_is_kept(aws, gate, runs):
    role = aws.leave_role(gate)
    aws.recorders.append({'name': 'default', 'roleARN': f'arn:aws:iam::{ACCOUNT}:role/{role}'})

    assert runs.list().kept[role] == 'still in use'


def test_service_log_groups_are_found_by_their_recorded_source(aws, gate, runs):
    aws.leave_snapshot(gate)
    aws.record(gate, 'Cluster', ('AWS::ECS::Cluster', 'honua-gate-cluster'), 'DELETE_COMPLETE')
    ours = {f'/aws/rds/instance/{GATE}-database-1/postgresql', '/aws/ecs/containerinsights/honua-gate-cluster/performance'}
    aws.log_groups.update({name: {} for name in ours | {'/aws/rds/instance/honua-gate-other/postgresql'}})

    runs.list()

    assert {name for name, item in runs.items.items() if item['resource_type'] == 'service-log-group'} == ours
    assert runs.kept['/aws/rds/instance/honua-gate-other/postgresql'] == 'no deleted stack on record made it'


def test_gate_named_resources_without_a_recorded_owner_are_only_reported(aws, runs):
    snapshot = aws.leave_snapshot(aws.add_stack(GATE))
    bucket = aws.leave_bucket(aws.stacks[-1])
    aws.resources[aws.stacks[-1]['StackId']] = []

    runs.list()

    assert runs.items == {}
    assert runs.kept[snapshot] == runs.kept[bucket] == 'no deleted stack on record made it'


def test_an_unreadable_listing_keeps_its_kind_and_every_key_and_turns_the_run_red(aws, gate, runs):
    bucket, key = aws.leave_bucket(gate), aws.leave_key(gate)
    aws.failing['list-backup-vaults'] = 'AccessDenied'

    runs.list()

    assert runs.code == 1
    assert bucket in runs.items
    assert runs.kept[key] == 'could not be read'
    assert GATE not in runs.details[key]


def test_an_incomplete_listing_is_not_trusted(aws, gate, runs, monkeypatch):
    key = aws.leave_key(gate)
    monkeypatch.setattr(aws, '_describe_trails', lambda _args: {'trailList': [], 'NextToken': 'more'}, raising=False)

    assert runs.list().kept[key] == 'could not be read'


def test_a_list_that_does_not_match_its_digest_deletes_nothing(aws, gate, runs):
    aws.leave_snapshot(gate)
    runs.list()
    runs.approved.write_text(runs.approved.read_text() + ' ')

    assert runs.delete('rds-snapshot') == 1
    assert aws.writes() == []


def test_a_list_of_another_account_deletes_nothing(aws, gate, runs):
    aws.leave_snapshot(gate)
    runs.list()
    runs.approved.write_text(runs.approved.read_text().replace('"account": "000000000000"', '"account": "1"'))

    assert runs.delete('rds-snapshot', sha256=digest(runs.approved.read_bytes())) == 1
    assert aws.writes() == []


@pytest.mark.parametrize('missing', ['--approved-list', '--approved-sha256', '--resource-type'])
def test_delete_cannot_start_without_an_approved_list(aws, tmp_path, missing):
    given = {'--approved-list': 'list.json', '--approved-sha256': '0' * 64, '--resource-type': 'rds-snapshot'}
    del given[missing]

    with pytest.raises(SystemExit):
        tool.main(['--out-dir', str(tmp_path), 'delete', *[text for pair in given.items() for text in pair]], aws)
    assert aws.calls == []


def test_only_listed_items_are_deleted(aws, gate, runs):
    listed = aws.leave_snapshot(gate)
    runs.list()
    later = aws.leave_snapshot(aws.add_stack('honua-gate-run-2'))

    assert runs.delete('rds-snapshot') == 0
    assert runs.results == {listed: 'deleted'}
    assert list(aws.snapshots) == [later]


@pytest.mark.parametrize('change', [
    lambda aws, bucket: pass_parameter(aws, bucket),
    lambda aws, bucket: aws.add_stack(GATE, 'c3', 'CREATE_IN_PROGRESS'),
    lambda aws, bucket: aws.buckets[bucket].update(tags={}),
    lambda aws, bucket: aws.buckets[bucket].update(created='2026-12-20T00:00:00+00:00'),
    lambda aws, bucket: aws.failing.update({'get-bucket-tagging': 'Throttling'}),
], ids=['borrowed', 'same-named stack', 'untagged', 'made again', 'unreadable'])
def test_an_item_that_changed_after_the_list_is_refused(aws, gate, runs, change):
    bucket = aws.leave_bucket(gate)
    runs.list()
    change(aws, bucket)

    assert runs.delete('s3-bucket') == 1
    assert runs.results == {bucket: 'refused'}
    assert aws.writes() == []


def test_a_stack_that_cloudformation_forgot_no_longer_proves_the_owner(aws, gate, runs):
    snapshot = aws.leave_snapshot(gate)
    runs.list()
    aws.stacks.remove(gate)

    assert runs.delete('rds-snapshot') == 1
    assert runs.results == {snapshot: 'refused'}


def test_the_limit_counts_attempted_deletions(aws, runs):
    for number in range(4):
        aws.leave_snapshot(aws.add_stack(f'honua-gate-run-{number}'))
    runs.list()

    assert runs.delete('rds-snapshot', '--limit', '3') == 0
    assert sorted(runs.results.values()) == ['deleted'] * 3 + ['not reached']
    assert runs.delete('rds-snapshot', '--limit', '3') == 0
    assert sorted(runs.results.values()) == ['already gone'] * 3 + ['deleted']


def test_a_failed_deletion_is_red_and_does_not_print_names(aws, gate, runs, capsys):
    snapshot = aws.leave_snapshot(gate)
    runs.list()
    aws.failing['delete-db-snapshot'] = 'AccessDenied'

    assert runs.delete('rds-snapshot') == 1
    assert runs.results == {snapshot: 'failed'}
    assert 'honua-gate' not in capsys.readouterr().out


def test_a_bucket_is_emptied_before_it_is_deleted(aws, gate, runs):
    bucket = aws.leave_bucket(gate)
    aws.objects[bucket] = ['a', 'b']
    runs.list()

    assert runs.delete('s3-bucket') == 0
    assert [command[1] for command in aws.writes()] == ['delete-objects', 'delete-bucket']


def test_the_workflow_lists_by_default_and_never_uploads_a_readable_file():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    inputs = workflow['on']['workflow_dispatch']['inputs']
    assert list(workflow['on']) == ['workflow_dispatch']
    assert inputs['mode']['default'] == 'list'
    assert inputs['resource_type']['options'] == list(KINDS)
    steps = {step.get('name'): step for step in workflow['jobs']['leftovers']['steps']}
    assert steps['Delete approved leftovers']['if'] == "inputs.mode == 'delete'"
    assert steps['Refuse a deletion without an approved list']['if'] == "inputs.mode != 'list'"
    assert steps['Upload the encrypted files']['with']['path'].endswith('*.gpg')


def test_a_tag_other_than_true_is_not_the_gate_tag(aws, gate, runs):
    snapshot = aws.leave_snapshot(gate, tags={'HonuaGate': 'false'})
    assert aws.snapshots[snapshot]['TagList'] == pairs({'HonuaGate': 'false'})

    assert runs.list().kept[snapshot] == 'not tagged HonuaGate=true'
