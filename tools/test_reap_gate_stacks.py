"""Unit tests for the honua-gate stack reaper and its workflow contract."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import yaml

import reap_gate_stacks as reaper
from launch_stack_aws import AwsCommandError

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / '.github/workflows/reap-gate-stacks.yml'
NOW = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.timezone.utc)
OLD = (NOW - dt.timedelta(hours=7)).isoformat()
YOUNG = (NOW - dt.timedelta(hours=1)).isoformat()
CONFIG = reaper.ReaperConfig(region='us-east-1', cfn_role_arn='cfn-role')
MUTATING = {'delete-stack', 'update-stack', 'continue-update-rollback'}


OWNED = [{'Key': 'HonuaGate', 'Value': 'true'}, {'Key': 'HonuaGateAttempt', 'Value': '1'}]


def stack(name, created=OLD, status='CREATE_COMPLETE', tags=None, protected=False, params=None):
    return {
        'StackName': name, 'StackId': f'id/{name}', 'CreationTime': created, 'StackStatus': status,
        'EnableTerminationProtection': protected,
        'Tags': OWNED if tags is None else tags,
        'Parameters': params if params is not None else [
            {'ParameterKey': 'Protection', 'ParameterValue': 'Watch'},
            {'ParameterKey': 'DatabaseDeletionProtection', 'ParameterValue': 'false'},
        ],
    }


class FakeAws:
    def __init__(self, stacks, delete_outcomes=None, snapshots=None, snapshot_error=False):
        self.stacks = {item['StackId']: dict(item) for item in stacks}
        self.delete_outcomes = {key: list(value) for key, value in (delete_outcomes or {}).items()}
        self.snapshots = snapshots or []
        self.snapshot_error = snapshot_error
        self.calls = []

    def _by_ref(self, ref):
        return next(item for key, item in self.stacks.items() if ref in (key, item['StackName']))

    def __call__(self, *command):
        self.calls.append(command)
        service, operation, *args = command
        handler = getattr(self, '_' + operation.replace('-', '_'), None)
        return handler(args) if handler else {}

    def _list_stacks(self, _args):
        return {'StackSummaries': [{'StackName': s['StackName'], 'StackId': s['StackId']}
                                   for s in self.stacks.values()]}

    def _describe_stacks(self, args):
        return {'Stacks': [self._by_ref(args[args.index('--stack-name') + 1])]}

    def _delete_stack(self, args):
        item = self._by_ref(args[args.index('--stack-name') + 1])
        outcomes = self.delete_outcomes.get(item['StackName'], ['DELETE_COMPLETE'])
        item['StackStatus'] = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        return {}

    def _update_stack(self, args):
        self._by_ref(args[args.index('--stack-name') + 1])['StackStatus'] = 'UPDATE_COMPLETE'
        return {}

    def _continue_update_rollback(self, args):
        self._by_ref(args[args.index('--stack-name') + 1])['StackStatus'] = 'UPDATE_ROLLBACK_COMPLETE'
        return {}

    def _list_stack_resources(self, _args):
        return {'StackResourceSummaries': [{'LogicalResourceId': 'Database', 'ResourceStatus': 'DELETE_FAILED'}]}

    def _describe_db_snapshots(self, _args):
        if self.snapshot_error:
            raise AwsCommandError('aws rds describe-db-snapshots failed (AccessDenied)', 'AccessDenied')
        return {'DBSnapshots': self.snapshots}

    def operations(self):
        return [call[1] for call in self.calls]


def run(fake, dry_run=False, clock=None):
    return reaper.reap(fake, (CONFIG, dry_run), clock or reaper.Clock(now=lambda: NOW, monotonic=lambda: 0.0))


def test_only_old_tagged_unkept_unprotected_stacks_are_deleted():
    fake = FakeAws([
        stack('honua-gate-1'),
        stack('honua-gate-2', created=YOUNG),
        stack('honua-gate-3', tags=[]),
        stack('honua-gate-4', tags=[*OWNED, {'Key': 'keep', 'Value': 'x'}]),
        stack('honua-gate-shared', tags=[{'Key': 'HonuaGate', 'Value': 'true'}]),
        stack('honua-gate-5', protected=True),
        stack('honua-gate-6', status='UPDATE_IN_PROGRESS'),
        stack('honua-r11'),
    ])
    report = run(fake)
    assert [item['stack'] for item in report.reaped] == ['honua-gate-1']
    reasons = {item['stack']: item['reason'] for item in report.skipped}
    assert reasons == {
        'honua-gate-2': 'younger than 6 hours', 'honua-gate-3': 'not tagged HonuaGate=true',
        'honua-gate-4': 'tagged keep', 'honua-gate-5': 'termination protection on',
        'honua-gate-6': 'status UPDATE_IN_PROGRESS',
        'honua-gate-shared': 'not a disposable run stack (no HonuaGateAttempt tag)',
    }
    deleted = [call for call in fake.calls if call[1] == 'delete-stack']
    assert deleted == [('cloudformation', 'delete-stack', '--stack-name', 'id/honua-gate-1')]


def test_deletion_protection_is_lowered_before_delete():
    fake = FakeAws([stack('honua-gate-7', params=[
        {'ParameterKey': 'Protection', 'ParameterValue': 'Contain'},
        {'ParameterKey': 'DatabaseDeletionProtection', 'ParameterValue': 'true'},
    ])])
    report = run(fake)
    operations = fake.operations()
    assert operations.index('update-stack') < operations.index('delete-stack')
    update = next(call for call in fake.calls if call[1] == 'update-stack')
    assert 'ParameterKey=Protection,ParameterValue=Watch' in update
    assert report.reaped == [{'stack': 'honua-gate-7', 'status': 'DELETE_COMPLETE'}]


def test_delete_failed_is_retried_once_then_reported_with_failed_resources():
    retried = FakeAws([stack('honua-gate-8', status='DELETE_FAILED')],
                      delete_outcomes={'honua-gate-8': ['DELETE_FAILED', 'DELETE_COMPLETE']})
    assert [item['status'] for item in run(retried).reaped] == ['DELETE_COMPLETE']
    assert retried.operations().count('delete-stack') == 2
    assert 'update-stack' not in retried.operations()

    stuck = FakeAws([stack('honua-gate-9')], delete_outcomes={'honua-gate-9': ['DELETE_FAILED']})
    report = run(stuck)
    assert stuck.operations().count('delete-stack') == 2
    assert report.failed == [{'stack': 'honua-gate-9', 'reason': 'DELETE_FAILED', 'failedResources': ['Database']}]


def test_failed_rollback_is_continued_before_delete():
    fake = FakeAws([stack('honua-gate-10', status='UPDATE_ROLLBACK_FAILED')])
    run(fake)
    operations = fake.operations()
    assert operations.index('continue-update-rollback') < operations.index('delete-stack')
    rollback = next(call for call in fake.calls if call[1] == 'continue-update-rollback')
    assert '--role-arn' in rollback and 'cfn-role' in rollback


def test_dry_run_makes_no_mutating_call():
    fake = FakeAws([stack('honua-gate-11', status='UPDATE_ROLLBACK_FAILED'), stack('honua-gate-12')])
    report = run(fake, dry_run=True)
    assert not MUTATING.intersection(fake.operations())
    assert [item['status'] for item in report.reaped] == ['WOULD_DELETE', 'WOULD_DELETE']


def test_retained_snapshots_are_reported_not_deleted():
    snapshots = [
        {'DBSnapshotIdentifier': 'honua-gate-13-database-final', 'DBInstanceIdentifier': 'x',
         'SnapshotCreateTime': OLD},
        {'DBSnapshotIdentifier': 'snap', 'DBInstanceIdentifier': 'honua-gate-13-db', 'SnapshotCreateTime': OLD},
        {'DBSnapshotIdentifier': 'other', 'DBInstanceIdentifier': 'honua-r11-db', 'SnapshotCreateTime': OLD},
    ]
    fake = FakeAws([stack('honua-gate-13')], snapshots=snapshots)
    report = run(fake)
    assert [item['snapshot'] for item in report.leftovers] == ['honua-gate-13-database-final', 'snap']
    assert not any('delete-db-snapshot' in call for call in fake.calls)
    assert report.failed == []

    denied = FakeAws([stack('honua-gate-14')], snapshot_error=True)
    leftovers = run(denied).leftovers
    assert leftovers[0]['snapshot'] is None and 'unavailable' in leftovers[0]['note']


def test_time_budget_stops_new_deletions_and_reports_the_rest():
    ticks = iter([0.0, 10.0, reaper.DELETION_BUDGET_SECONDS + 1.0])
    clock = reaper.Clock(now=lambda: NOW, monotonic=lambda: next(ticks))
    fake = FakeAws([stack('honua-gate-15'), stack('honua-gate-16')])
    report = run(fake, clock=clock)
    assert [item['stack'] for item in report.reaped] == ['honua-gate-15']
    assert report.failed == [{'stack': 'honua-gate-16', 'reason': 'deletion time budget spent; next run'}]


class MissingStackAws(FakeAws):
    def _describe_stacks(self, args):
        raise AwsCommandError('aws cloudformation describe-stacks failed (ValidationError)', 'ValidationError')


def test_run_teardown_deletes_its_own_young_stack():
    fake = FakeAws([stack('honua-gate-cr-9', created=YOUNG)])
    report = reaper.tear_down(fake, ('honua-gate-cr-9', '1'), CONFIG)
    assert report.reaped == [{'stack': 'honua-gate-cr-9', 'status': 'DELETE_COMPLETE'}]


def test_run_teardown_refuses_a_stack_of_another_attempt():
    fake = FakeAws([stack('honua-gate-cr-9', created=YOUNG)])
    try:
        reaper.tear_down(fake, ('honua-gate-cr-9', '2'), CONFIG)
    except reaper.ObservationError as error:
        assert 'attempt 2' in str(error)
    else:
        raise AssertionError('a stack of another attempt was deleted')
    assert 'delete-stack' not in fake.operations()


def test_run_teardown_of_a_stack_never_created_passes():
    report = reaper.tear_down(MissingStackAws([]), ('honua-gate-cr-9', '1'), CONFIG)
    assert report.skipped == [{'stack': 'honua-gate-cr-9', 'reason': 'not created or already deleted'}]
    assert not report.failed


def test_summary_and_exit_code(tmp_path, monkeypatch):
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    monkeypatch.setenv('HONUA_GATE_CFN_ROLE_ARN', 'cfn-role')
    fake = FakeAws([stack('honua-gate-17', created='2026-01-01T00:00:00+00:00')], delete_outcomes={'honua-gate-17': ['DELETE_FAILED']})
    monkeypatch.setattr(reaper, 'AwsCliAdapter', lambda config: fake)
    out = tmp_path / 'reaper.json'
    assert reaper.main(['--out', str(out)]) == 1
    payload = json.loads(out.read_text())
    assert payload['failed'][0]['stack'] == 'honua-gate-17'
    assert '| honua-gate-17 | failed |' in summary.read_text()
    assert 'arn:' not in summary.read_text()


def test_workflow_uses_the_gate_environment_and_chained_lane_role():
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text())
    triggers = workflow.get('on') or workflow.get(True)
    assert 'schedule' in triggers and 'workflow_dispatch' in triggers
    job = workflow['jobs']['reap']
    assert job['environment'] == 'gate'
    assert "github.ref == 'refs/heads/trunk'" in job['if']
    assert workflow['permissions'] == {'contents': 'read', 'id-token': 'write'}
    assumed = [step['with'] for step in job['steps'] if 'configure-aws-credentials' in step.get('uses', '')]
    assert assumed[0]['role-to-assume'] == '${{ vars.HONUA_GATE_RELEASE_ROLE_ARN }}'
    assert assumed[1]['role-to-assume'] == '${{ vars.HONUA_GATE_LANE_ROLE_ARN }}'
    assert assumed[1]['role-chaining'] is True
    reap_step = next(step for step in job['steps'] if 'reap_gate_stacks.py' in step.get('run', ''))
    assert reap_step['env']['HONUA_GATE_CFN_ROLE_ARN'] == '${{ vars.HONUA_GATE_CFN_ROLE_ARN }}'
