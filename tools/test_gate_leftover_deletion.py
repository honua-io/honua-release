"""Delete mode: the approved list, the checks at deletion time, and the workflow that runs the tool."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import clean_gate_leftovers as tool
from gate_leftovers.kinds import KINDS
from gate_leftovers.records import digest
from gate_leftovers_fake import GATE, PROTECTED_STACK, FakeAccount
from gate_leftovers_runs import Runs, leave_everything, pass_parameter

WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/clean-gate-leftovers.yml'


@pytest.fixture
def runs(tmp_path, monkeypatch):
    monkeypatch.setenv(tool.PROTECTED_VARIABLE, PROTECTED_STACK)
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    return Runs(FakeAccount(), tmp_path)


def test_everything_goes_in_order_from_one_approved_list(runs):
    names = leave_everything(runs.aws, runs.gate)
    runs.list()

    for kind in KINDS:
        if kind == 'kms-key':
            assert runs.delete(kind) == 1, 'the secret is still in its recovery window'
            runs.aws.secrets.clear()
        assert runs.delete(kind) == 0

    assert not (runs.aws.snapshots or runs.aws.vaults or runs.aws.buckets or runs.aws.log_groups or runs.aws.parameters or runs.aws.pools
                or runs.aws.roles)
    assert runs.aws.keys[names['kms-key']]['state'] == 'PendingDeletion'


def test_a_key_waits_for_the_snapshot_it_encrypts(runs):
    key = runs.aws.leave_key(runs.gate)
    snapshot = runs.aws.leave_snapshot(runs.gate, key)
    runs.list()
    assert runs.items[key]['waits_for'] == [f'rds-snapshot {snapshot}']

    assert runs.delete('kms-key') == 1
    assert runs.results == {key: 'refused'}
    assert runs.aws.writes() == []

    assert runs.delete('rds-snapshot') == 0
    assert runs.delete('kms-key') == 0
    assert runs.aws.keys[key]['state'] == 'PendingDeletion'


def test_a_list_that_does_not_match_its_digest_deletes_nothing(runs):
    runs.aws.leave_snapshot(runs.gate)
    runs.list()
    runs.approved.write_text(runs.approved.read_text() + ' ')

    assert runs.delete('rds-snapshot') == 1
    assert runs.aws.writes() == []


def test_a_list_of_another_account_deletes_nothing(runs):
    runs.aws.leave_snapshot(runs.gate)
    runs.list()
    runs.approved.write_text(runs.approved.read_text().replace('"account": "000000000000"', '"account": "1"'))
    runs.sha256 = digest(runs.approved.read_bytes())

    assert runs.delete('rds-snapshot') == 1
    assert runs.aws.writes() == []


@pytest.mark.parametrize('missing', ['--approved-list', '--approved-sha256', '--resource-type'])
def test_delete_cannot_start_without_an_approved_list(runs, tmp_path, missing):
    given = {'--approved-list': 'list.json', '--approved-sha256': '0' * 64, '--resource-type': 'rds-snapshot'}
    del given[missing]

    with pytest.raises(SystemExit):
        tool.main(['--out-dir', str(tmp_path), 'delete', *[text for pair in given.items() for text in pair]], runs.aws)
    assert runs.aws.calls == []


def test_only_listed_items_are_deleted(runs):
    listed = runs.aws.leave_snapshot(runs.gate)
    runs.list()
    later = runs.aws.leave_snapshot(runs.aws.add_stack('honua-gate-run-2'))

    assert runs.delete('rds-snapshot') == 0
    assert runs.results == {listed: 'deleted'}
    assert list(runs.aws.snapshots) == [later]


@pytest.mark.parametrize('change', [
    lambda aws, bucket: pass_parameter(aws, bucket),
    lambda aws, bucket: aws.add_stack(GATE, 'c3', 'CREATE_IN_PROGRESS'),
    lambda aws, bucket: aws.buckets[bucket].update(tags={}),
    lambda aws, bucket: aws.buckets[bucket].update(created='2026-12-20T00:00:00+00:00'),
    lambda aws, bucket: aws.objects.update({bucket: ['written later']}),
    lambda aws, bucket: aws.failing.update({'get-bucket-tagging': 'Throttling'}),
], ids=['borrowed', 'same-named stack', 'untagged', 'made again', 'grown', 'unreadable'])
def test_an_item_that_changed_after_the_list_is_refused(runs, change):
    bucket = runs.aws.leave_bucket(runs.gate)
    runs.list()
    change(runs.aws, bucket)

    assert runs.delete('s3-bucket') == 1
    assert runs.results == {bucket: 'refused'}
    assert runs.aws.writes() == []


def test_a_stack_that_cloudformation_forgot_no_longer_proves_the_owner(runs):
    snapshot = runs.aws.leave_snapshot(runs.gate)
    runs.list()
    runs.aws.stacks.remove(runs.gate)

    assert runs.delete('rds-snapshot') == 1
    assert runs.results == {snapshot: 'refused'}


def test_the_limit_counts_attempted_deletions(runs):
    for number in range(4):
        runs.aws.leave_snapshot(runs.aws.add_stack(f'honua-gate-run-{number}'))
    runs.list()

    assert runs.delete('rds-snapshot', '--limit', '3') == 0
    assert sorted(runs.results.values()) == ['deleted'] * 3 + ['not reached']
    assert runs.delete('rds-snapshot', '--limit', '3') == 0
    assert sorted(runs.results.values()) == ['already gone'] * 3 + ['deleted']


def test_later_batches_pass_over_what_is_already_scheduled(runs):
    for name in ('one', 'two', 'three'):
        runs.aws.leave_secret(runs.gate, name)
    runs.list()

    assert runs.delete('secret', '--limit', '2') == 0
    assert runs.delete('secret', '--limit', '2') == 0
    assert sorted(runs.results.values()) == ['already scheduled'] * 2 + ['deleted']


def test_a_recovery_point_that_aws_only_expires_is_a_failure(runs, monkeypatch):
    vault = runs.aws.leave_vault(runs.gate)
    runs.list()
    monkeypatch.setattr(runs.aws, '_delete_recovery_point', lambda _args: {})

    assert runs.delete('backup-recovery-point') == 1
    assert runs.results == {f'arn:point:{vault}': 'failed'}


def test_a_bucket_with_long_names_is_emptied_in_arguments_that_fit(runs):
    bucket = runs.aws.leave_bucket(runs.gate)
    runs.aws.objects[bucket] = [f'{number:03}' + 'k' * 1000 for number in range(300)]
    runs.list()

    assert runs.delete('s3-bucket') == 0
    arguments = [command[-1] for command in runs.aws.calls if command[1] == 'delete-objects']
    assert len(arguments) > 1
    assert max(map(len, arguments)) < 128 * 1024


def test_a_failed_deletion_is_red_and_does_not_print_names(runs, capsys):
    snapshot = runs.aws.leave_snapshot(runs.gate)
    runs.list()
    runs.aws.failing['delete-db-snapshot'] = 'AccessDenied'

    assert runs.delete('rds-snapshot') == 1
    assert runs.results == {snapshot: 'failed'}
    assert 'honua-gate' not in capsys.readouterr().out


def test_an_interrupted_run_leaves_a_record_of_what_it_did(runs, monkeypatch):
    first = runs.aws.leave_snapshot(runs.aws.add_stack('honua-gate-run-1'))
    second = runs.aws.leave_snapshot(runs.aws.add_stack('honua-gate-run-2'))
    runs.list()
    delete = runs.aws._delete_db_snapshot

    def interrupt_at_second(args):
        if second in args:
            raise KeyboardInterrupt
        return delete(args)

    monkeypatch.setattr(runs.aws, '_delete_db_snapshot', interrupt_at_second)
    with pytest.raises(KeyboardInterrupt):
        runs.delete('rds-snapshot')

    assert runs.outcomes() == {first: 'deleted', second: 'started'}


def test_a_bucket_is_emptied_before_it_is_deleted(runs):
    bucket = runs.aws.leave_bucket(runs.gate)
    runs.aws.objects[bucket] = ['a', 'b']
    runs.list()

    assert runs.delete('s3-bucket') == 0
    assert [command[1] for command in runs.aws.writes()] == ['delete-objects', 'delete-bucket']


def test_the_workflow_lists_by_default_and_never_uploads_a_readable_file():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    inputs = workflow['on']['workflow_dispatch']['inputs']
    assert list(workflow['on']) == ['workflow_dispatch']
    assert inputs['mode']['default'] == 'list'
    assert inputs['resource_type']['options'] == list(KINDS)
    steps = {step.get('name'): step for step in workflow['jobs']['leftovers']['steps']}
    assert steps['Delete approved leftovers']['if'] == "inputs.mode == 'delete'"
    assert steps['Refuse a deletion without an approved list']['if'] == "inputs.mode != 'list'"
    assert 'vars.HONUA_GATE_LEFTOVER_APPROVED_SHA256' in str(steps['Refuse a deletion without an approved list']['env'])
    assert steps['Upload the encrypted files']['with']['path'].endswith('*.gpg')
    regions = {step['with']['aws-region'] for step in workflow['jobs']['leftovers']['steps']
               if 'configure-aws-credentials' in step.get('uses', '')}
    catalog = yaml.safe_load((WORKFLOW.parents[2] / 'certification/parameter-packages.v1.json').read_text(encoding='utf-8'))
    assert {pkg['region'] for pkg in catalog['packages']} == regions == {tool.DEFAULT_REGION}
