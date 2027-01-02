"""Unit tests for the honua-gate stack reaper and its workflow contract."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
import yaml

from gate_buckets import DELETE_OBJECTS_BATCH
from gate_lane_role_fake import as_gate_lane
import reap_gate_stacks as reaper
from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError
from leftover_account_fake import LeftoverAccount, bucket_arn

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / '.github/workflows/reap-gate-stacks.yml'
NOW = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.timezone.utc)
OLD = (NOW - dt.timedelta(hours=7)).isoformat()
YOUNG = (NOW - dt.timedelta(hours=1)).isoformat()
CONFIG = reaper.ReaperConfig(region='us-east-1', cfn_role_arn='arn:aws:iam::000000000000:role/cfn-role')
STACK_ARN = 'arn:aws:cloudformation:us-east-1:000000000000:stack/{}/1'
MUTATING = {'delete-stack', 'update-stack', 'continue-update-rollback', 'update-termination-protection'}
DEFAULT_INSTALL = [{'ParameterKey': 'DeletionProtection', 'ParameterValue': 'true'}]


OWNED = [{'Key': 'HonuaGate', 'Value': 'true'}, {'Key': 'HonuaGateAttempt', 'Value': '1'}]


def stack(name, created=OLD, status='CREATE_COMPLETE', tags=None, protected=False, params=None):
    return {
        'StackName': name, 'StackId': STACK_ARN.format(name), 'CreationTime': created, 'StackStatus': status,
        'EnableTerminationProtection': protected,
        'Tags': OWNED if tags is None else tags,
        'Parameters': params if params is not None else [
            {'ParameterKey': 'Protection', 'ParameterValue': 'Watch'},
            {'ParameterKey': 'DatabaseDeletionProtection', 'ParameterValue': 'false'},
        ],
    }


@pytest.mark.parametrize('answer', [{}, {'StackResourceSummaries': None}])
def test_a_resource_list_the_answer_does_not_hold_is_not_an_empty_stack(answer):
    with pytest.raises(ObservationError, match='Incomplete stack resource response'):
        reaper._failed_resources(lambda *_command: answer, STACK_ARN.format('honua-gate-1'))


TEMPLATE = {'Resources': {'Database': {'Type': 'AWS::RDS::DBInstance', 'DeletionPolicy': 'Snapshot'}}}


class FakeAws:
    def __init__(self, stacks, delete_outcomes=None):
        self.stacks = {item['StackId']: dict(item) for item in stacks}
        self.delete_outcomes = {key: list(value) for key, value in (delete_outcomes or {}).items()}
        self.account = LeftoverAccount()
        self.calls = []
        self._as_lane = as_gate_lane(self._answer)

    def _by_ref(self, ref):
        return next(item for key, item in self.stacks.items() if ref in (key, item['StackName']))

    def __call__(self, *command):
        self.calls.append(command)
        return self._as_lane(*command)

    def _answer(self, service, operation, *args):
        if self.account.answers(service, operation):
            return self.account(service, operation, *args)
        handler = getattr(self, '_' + operation.replace('-', '_'), None)
        answer = handler(args) if handler else {}
        return self._after_deletion(answer, args) if operation == 'list-stack-resources' else answer

    def _after_deletion(self, answer, args):
        """A deleted stack lists each resource as deleted or skipped, whatever its status was before."""
        if self._by_ref(args[args.index('--stack-name') + 1])['StackStatus'] != 'DELETE_COMPLETE':
            return answer
        return {'StackResourceSummaries': [
            {**item, 'ResourceStatus': 'DELETE_SKIPPED' if item['ResourceStatus'] == 'DELETE_SKIPPED' else 'DELETE_COMPLETE'}
            for item in answer['StackResourceSummaries']]}

    def _list_stacks(self, args):
        given = args[args.index('--stack-status-filter') + 1:] if '--stack-status-filter' in args else ()
        statuses = set(given) or {s['StackStatus'] for s in self.stacks.values()}
        return {'StackSummaries': [{'StackName': s['StackName'], 'StackId': s['StackId'],
                                    'DeletionTime': s.get('DeletionTime')}
                                   for s in self.stacks.values() if s['StackStatus'] in statuses]}

    def _describe_stacks(self, args):
        ref = args[args.index('--stack-name') + 1]
        item = self._by_ref(ref)
        if item['StackStatus'] == 'DELETE_COMPLETE' and ref == item['StackName']:
            raise AwsCommandError('aws cloudformation describe-stacks failed (ValidationError)', 'ValidationError')
        return {'Stacks': [item]}

    def _delete_stack(self, args):
        item = self._by_ref(args[args.index('--stack-name') + 1])
        if item['EnableTerminationProtection']:
            raise AwsCommandError('aws cloudformation delete-stack failed (ValidationError)', 'ValidationError')
        outcomes = self.delete_outcomes.get(item['StackName'], ['DELETE_COMPLETE'])
        item['StackStatus'] = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        return {}

    def _update_termination_protection(self, args):
        assert '--no-enable-termination-protection' in args
        self._by_ref(args[args.index('--stack-name') + 1])['EnableTerminationProtection'] = False
        return {}

    def _update_stack(self, args):
        self._by_ref(args[args.index('--stack-name') + 1])['StackStatus'] = 'UPDATE_COMPLETE'
        return {}

    def _continue_update_rollback(self, args):
        self._by_ref(args[args.index('--stack-name') + 1])['StackStatus'] = 'UPDATE_ROLLBACK_COMPLETE'
        return {}

    def _list_stack_resources(self, args):
        item = self._by_ref(args[args.index('--stack-name') + 1])
        return {'StackResourceSummaries': [_deleted_resource(
            'Database', 'AWS::RDS::DBInstance', f"{item['StackName']}-database-1", 'DELETE_FAILED')]}

    def _get_template(self, _args):
        return {'TemplateBody': TEMPLATE}

    def operations(self):
        return [call[1] for call in self.calls]


def run(fake, dry_run=False, clock=None, run_status=lambda _run_id: 'completed'):
    return reaper.reap(
        fake, (CONFIG, dry_run), clock or reaper.Clock(now=lambda: NOW, monotonic=lambda: 0.0), run_status)


def test_only_old_tagged_unkept_stacks_are_deleted():
    fake = FakeAws([
        stack('honua-gate-1'),
        stack('honua-gate-2', created=YOUNG),
        stack('honua-gate-3', tags=[]),
        stack('honua-gate-4', tags=[*OWNED, {'Key': 'keep', 'Value': 'x'}]),
        stack('honua-gate-shared', tags=[{'Key': 'HonuaGate', 'Value': 'true'}]),
        stack('honua-gate-5', protected=True, created=YOUNG),
        stack('honua-gate-6', status='UPDATE_IN_PROGRESS'),
        stack('honua-r11'),
    ])
    report = run(fake)
    assert [item['stack'] for item in report.reaped] == ['honua-gate-1']
    reasons = {item['stack']: item['reason'] for item in report.skipped}
    assert reasons == {
        'honua-gate-2': 'younger than 6 hours', 'honua-gate-3': 'not tagged HonuaGate=true',
        'honua-gate-4': 'tagged keep', 'honua-gate-5': 'younger than 6 hours',
        'honua-gate-6': 'status UPDATE_IN_PROGRESS',
        'honua-gate-shared': 'not a disposable run stack (no HonuaGateAttempt tag)',
    }
    assert report.failed == []
    deleted = [call for call in fake.calls if call[1] == 'delete-stack']
    assert deleted == [('cloudformation', 'delete-stack', '--stack-name', STACK_ARN.format('honua-gate-1'))]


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


@pytest.mark.parametrize('deleted_by', ['the sweep', 'its own run'])
def test_a_default_install_loses_its_termination_protection_and_is_deleted(deleted_by):
    fake = FakeAws([stack('honua-gate-7', protected=True, params=DEFAULT_INSTALL)])
    report = run(fake) if deleted_by == 'the sweep' else reaper.tear_down(fake, ('honua-gate-7', '1'), CONFIG)
    assert [call[1] for call in fake.calls if call[1] in MUTATING] == [
        'update-stack', 'update-termination-protection', 'delete-stack']
    assert report.reaped == [{'stack': 'honua-gate-7', 'status': 'DELETE_COMPLETE'}] and report.failed == []


@pytest.mark.parametrize('name, tags', [
    ('honua-dogfood', []), ('honua-dogfood', OWNED), ('honua-r11', []), ('honua-r11', OWNED),
    ('honua-gate-1', []), ('honua-gate-1', OWNED[:1]), ('honua-gate-1', OWNED[1:]),
])
@pytest.mark.parametrize('protected', [True, False])
def test_no_deletion_path_changes_a_stack_that_is_not_a_gate_runs_own(name, tags, protected):
    fake = FakeAws([stack(name, tags=tags, protected=protected, params=DEFAULT_INSTALL)])
    run(fake)
    # Without the lane role's own limits, so that only the tool's checks stand between it and the stack.
    fake._as_lane = fake._answer
    with pytest.raises(ObservationError):
        reaper.delete_stack(fake, fake._by_ref(name), CONFIG.cfn_role_arn)
    with pytest.raises(ObservationError):
        reaper.tear_down(fake, (name, '1'), CONFIG)
    assert not any(call[0] == 'rds' for call in fake.calls)
    assert not MUTATING.intersection(fake.operations())
    assert fake._by_ref(name)['StackStatus'] == 'CREATE_COMPLETE'
    assert fake._by_ref(name)['EnableTerminationProtection'] is protected


@pytest.mark.parametrize('changes, fails', [
    ({'Tags': OWNED[:1]}, True), ({'Tags': []}, True), ({'StackStatus': 'UPDATE_IN_PROGRESS'}, True),
    ({'StackStatus': 'UPDATE_FAILED'}, True), ({'StackStatus': 'IMPORT_COMPLETE'}, True),
    ({'Tags': [*OWNED, {'Key': 'keep', 'Value': 'x'}]}, False), ({'ParentId': 'parent'}, False),
    ({'CreationTime': YOUNG}, False),
])
@pytest.mark.parametrize('dry_run', [True, False])
def test_an_old_protected_stack_that_stays_fails_the_run_unless_it_is_kept_on_purpose(changes, fails, dry_run):
    fake = FakeAws([{**stack('honua-gate-1', protected=True), **changes}])
    report = run(fake, dry_run=dry_run)
    assert [item['stack'] for item in report.skipped] == ['honua-gate-1']
    assert [item['stack'] for item in report.failed] == (['honua-gate-1'] if fails else [])
    assert not MUTATING.intersection(fake.operations())


OLDER_THAN_ANY_RUN = (NOW - dt.timedelta(hours=25)).isoformat()


@pytest.mark.parametrize('created, fails', [(OLD, False), (OLDER_THAN_ANY_RUN, True)])
def test_a_stack_whose_run_is_still_going_stays_and_the_report_says_so(created, fails):
    fake = FakeAws([stack('honua-gate-1', created=created, protected=True), stack('honua-gate-2', tags=[
        OWNED[0], {'Key': 'HonuaGateAttempt', 'Value': 'run-200-attempt-1'}])])
    report = run(fake, run_status=lambda run_id: 'in_progress' if run_id == '1' else 'completed')
    assert report.skipped == [{'stack': 'honua-gate-1', 'reason': 'its run is still in progress'}]
    assert [item['stack'] for item in report.reaped] == ['honua-gate-2']
    assert [item['stack'] for item in report.failed] == (['honua-gate-1'] if fails else [])
    assert '| honua-gate-1 | skipped | its run is still in progress |' in reaper.step_summary(report)


def test_a_stack_whose_run_cannot_be_read_stays_and_fails_the_sweep():
    def unreadable(_run_id):
        raise ObservationError('run 1 could not be read from GitHub')

    fake = FakeAws([stack('honua-gate-1')])
    assert run(fake, run_status=unreadable).failed == [
        {'stack': 'honua-gate-1', 'reason': 'not deleted: run 1 could not be read from GitHub'}]
    assert not MUTATING.intersection(fake.operations())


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
    assert '--role-arn' in rollback and CONFIG.cfn_role_arn in rollback


def test_dry_run_makes_no_mutating_call():
    fake = FakeAws([stack('honua-gate-11', status='UPDATE_ROLLBACK_FAILED'), stack('honua-gate-12')])
    report = run(fake, dry_run=True)
    assert not MUTATING.intersection(fake.operations())
    assert [item['status'] for item in report.reaped] == ['WOULD_DELETE', 'WOULD_DELETE']


def _final_snapshot(stack_name):
    return {'stack': stack_name, 'type': 'AWS::RDS::DBSnapshot', 'logicalId': 'Database', 'name': 'final',
            'state': 'kept', 'accepted': True}


@pytest.mark.parametrize('deleted_by', ['the sweep', 'its own run'])
def test_what_a_stack_leaves_is_reported_not_deleted_whoever_deleted_it(deleted_by):
    status = 'CREATE_COMPLETE' if deleted_by == 'the sweep' else 'DELETE_COMPLETE'
    fake = FakeAws([{**stack('honua-gate-13', status=status), 'DeletionTime': YOUNG}])
    fake.account.add_snapshot('final', 'honua-gate-13-database-1', YOUNG)
    fake.account.add_snapshot('other', 'honua-r11-database-1', YOUNG)
    report = run(fake)
    assert report.leftovers == [_final_snapshot('honua-gate-13')] and report.failed == []
    assert not any('delete-db-snapshot' in call for call in fake.calls)
    assert '| honua-gate-13 | kept | AWS::RDS::DBSnapshot Database final (kept) |' in reaper.step_summary(report)


def test_an_undocumented_leftover_fails_the_sweep_and_is_still_listed():
    fake = FakeAws([stack('honua-gate-14')])
    fake.account.buckets = {'honua-gate-14-stray': YOUNG}
    report = run(fake)
    assert [(item['name'], item['accepted']) for item in report.leftovers] == [('honua-gate-14-stray', False)]
    assert report.failed[0]['failedResources'] == ['AWS::S3::Bucket honua-gate-14-stray (kept)']


def test_a_leftover_read_that_is_refused_fails_the_sweep():
    denied = FakeAws([stack('honua-gate-14')])
    denied.account.errors = {'describe-db-snapshots': 'AccessDenied'}
    report = run(denied)
    assert report.leftovers == [] and 'snapshots of Database' in report.failed[0]['reason']


def test_a_malformed_snapshot_answer_is_noted_as_an_unavailable_check():
    fake = FakeAws([stack('honua-gate-14')])
    fake.account._answers['rds', 'describe-db-snapshots'] = lambda _args: {}
    note, = reaper.retained_snapshots(fake, 'honua-gate-14', STACK_ARN.format('honua-gate-14'))
    assert note['snapshot'] is None and 'snapshot check unavailable' in note['note']


def test_a_nested_stack_is_reported_once_with_its_parent():
    nested = {**stack('honua-gate-14-Install-1', status='DELETE_COMPLETE'), 'DeletionTime': YOUNG,
              'ParentId': STACK_ARN.format('honua-gate-14')}
    fake = FakeAws([nested])
    fake.account.add_snapshot('final', 'honua-gate-14-Install-1-database-1', YOUNG)
    assert run(fake).leftovers == []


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
    assert report.skipped == [{'stack': 'honua-gate-cr-9', 'reason': 'not created'}]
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
    assert workflow['permissions'] == {'actions': 'read', 'contents': 'read', 'id-token': 'write'}
    assumed = [step['with'] for step in job['steps'] if 'configure-aws-credentials' in step.get('uses', '')]
    assert assumed[0]['role-to-assume'] == '${{ vars.HONUA_GATE_RELEASE_ROLE_ARN }}'
    assert assumed[1]['role-to-assume'] == '${{ vars.HONUA_GATE_LANE_ROLE_ARN }}'
    assert assumed[1]['role-chaining'] is True
    reap_step = next(step for step in job['steps'] if 'reap_gate_stacks.py' in step.get('run', ''))
    assert reap_step['env']['HONUA_GATE_CFN_ROLE_ARN'] == '${{ vars.HONUA_GATE_CFN_ROLE_ARN }}'
    regions = {step['aws-region'] for step in assumed}
    catalog = json.loads((ROOT / 'certification/parameter-packages.v1.json').read_text(encoding='utf-8'))
    assert {pkg['region'] for pkg in catalog['packages']} == regions == {reaper.DEFAULT_REGION}


TRAIL_STACK_ID = 'arn:aws:cloudformation:us-east-1:000000000000:stack/honua-gate-20/5f2c'
TRAIL_TEMPLATE = {'Resources': {
    'ProtectionTrailBucket': {'Type': 'AWS::S3::Bucket', 'DeletionPolicy': 'Retain'},
    'ProtectionTrailBucketPolicy': {'Type': 'AWS::S3::BucketPolicy', 'DeletionPolicy': 'RetainExceptOnCreate',
                                    'Properties': {'Bucket': {'Ref': 'ProtectionTrailBucket'}}},
    'ProtectionTrail': {'Type': 'AWS::CloudTrail::Trail', 'DeletionPolicy': 'RetainExceptOnCreate',
                        'Properties': {'S3BucketName': {'Ref': 'ProtectionTrailBucket'}}},
    'StackKey': {'Type': 'AWS::KMS::Key', 'DeletionPolicy': 'Retain'},
    'Database': {'Type': 'AWS::RDS::DBInstance', 'DeletionPolicy': 'Snapshot'},
}}
OLD_TEMPLATE_PARAMS = [{'ParameterKey': 'Protection', 'ParameterValue': 'Contain'},
                       {'ParameterKey': 'DatabaseDeletionProtection', 'ParameterValue': 'true'}]
NEW_TEMPLATE_PARAMS = [{'ParameterKey': 'Protection', 'ParameterValue': 'Contain'},
                       {'ParameterKey': 'DeletionProtection', 'ParameterValue': 'true'}]
TRAIL_OPERATIONS = ['delete-trail', 'list-object-versions', 'delete-objects', 'delete-bucket']


def _deleted_resource(logical_id, resource_type, physical_id, status='DELETE_SKIPPED'):
    return {'LogicalResourceId': logical_id, 'ResourceType': resource_type,
            'PhysicalResourceId': physical_id, 'ResourceStatus': status}


def _package_resources(package, trail_name='honua-protection-5f2c'):
    """What a deleted stack lists: the customer package keeps its trail, the qualification package deletes it."""
    trail_status = 'DELETE_SKIPPED' if package == 'customer' else 'DELETE_COMPLETE'
    return [
        _deleted_resource('ProtectionTrail', 'AWS::CloudTrail::Trail', trail_name, trail_status),
        _deleted_resource('ProtectionTrailBucket', 'AWS::S3::Bucket', 'gate-trail-bucket'),
        _deleted_resource('ProtectionTrailBucketPolicy', 'AWS::S3::BucketPolicy', 'gate-trail-policy'),
        _deleted_resource('StackKey', 'AWS::KMS::Key', 'key-1'),
        _deleted_resource('Database', 'AWS::RDS::DBInstance', 'honua-gate-20-database-1', 'DELETE_COMPLETE'),
    ]


class TrailAws(FakeAws):
    """One stack with its deleted resources; `bucket` holds versions and `errors` codes to raise per operation.

    It refuses nothing, so it shows how a trail is removed by a role that may do so. The lane role may not."""

    def __init__(self, trail_stack, resources, scenario=None):
        super().__init__([trail_stack])
        self._as_lane = self._answer
        self.account.keys = {'key-1': 'Enabled'}
        self.account.buckets = {'gate-trail-bucket': YOUNG}
        self.account.add_snapshot('final', 'honua-gate-20-database-1', YOUNG)
        scenario = scenario or {}
        self.resources = resources
        self.versions = list(scenario.get('versions', [{'Key': 'AWSLogs/a.json.gz', 'VersionId': 'v1'}]))
        self.markers = [{'Key': 'AWSLogs/b.json.gz', 'VersionId': 'm1'}]
        self.errors = {key: list(value) for key, value in scenario.get('errors', {}).items()}

    def __call__(self, *command):
        pending = self.errors.get(command[1])
        if pending:
            self.calls.append(command)
            code = pending.pop(0)
            raise AwsCommandError(f'aws {command[0]} {command[1]} failed ({code})', code)
        return super().__call__(*command)

    def _list_stack_resources(self, _args):
        return {'StackResourceSummaries': self.resources}

    def _get_template(self, _args):
        return {'TemplateBody': TRAIL_TEMPLATE}

    def _list_object_versions(self, _args):
        return {'Versions': self.versions, 'DeleteMarkers': self.markers}

    def _delete_objects(self, args):
        deleted = json.loads(args[args.index('--delete') + 1])['Objects']
        self.versions = [item for item in self.versions if item not in deleted]
        self.markers = [item for item in self.markers if item not in deleted]
        return {}


def _trail_stack(params):
    return {**stack('honua-gate-20', params=params), 'StackId': TRAIL_STACK_ID}


@pytest.mark.parametrize('params', [OLD_TEMPLATE_PARAMS, NEW_TEMPLATE_PARAMS], ids=['old-template', 'new-template'])
@pytest.mark.parametrize('package', ['customer', 'qualification'])
def test_teardown_removes_the_trail_only_a_customer_package_stack_keeps(params, package):
    fake = TrailAws(_trail_stack(params), _package_resources(package))
    report = reaper.tear_down(fake, ('honua-gate-20', '1'), CONFIG)
    update = next(call for call in fake.calls if call[1] == 'update-stack')
    if params is NEW_TEMPLATE_PARAMS:
        assert 'ParameterKey=DeletionProtection,ParameterValue=false' in update
        assert 'ParameterKey=Protection,UsePreviousValue=true' in update
        assert not any('DatabaseDeletionProtection' in token for token in update)
    else:
        assert 'ParameterKey=Protection,ParameterValue=Watch' in update
        assert 'ParameterKey=DatabaseDeletionProtection,ParameterValue=false' in update
    operations = fake.operations()
    after_delete = operations[operations.index('delete-stack'):]
    assert report.failed == []
    retained = ['StackKey']
    if package == 'customer':
        assert [op for op in after_delete if op in TRAIL_OPERATIONS] == TRAIL_OPERATIONS
        assert ('cloudtrail', 'delete-trail', '--name', 'honua-protection-5f2c') in fake.calls
        assert ('s3api', 'delete-bucket', '--bucket', 'gate-trail-bucket') in fake.calls
        deleted = json.loads(next(call for call in fake.calls if call[1] == 'delete-objects')[-1])['Objects']
        assert deleted == [{'Key': 'AWSLogs/a.json.gz', 'VersionId': 'v1'}, {'Key': 'AWSLogs/b.json.gz', 'VersionId': 'm1'}]
        assert report.removed_trails == [
            {'stack': 'honua-gate-20', 'trail': 'honua-protection-5f2c', 'bucket': 'gate-trail-bucket'}]
    else:
        assert not set(TRAIL_OPERATIONS) & set(operations)
        assert report.removed_trails == []
        retained = ['ProtectionTrailBucket', 'ProtectionTrailBucketPolicy', 'StackKey']
    assert sorted(item['logicalId'] for item in report.leftovers) == ['Database', *retained]
    assert all(item['accepted'] for item in report.leftovers)


def test_a_replaced_trail_bucket_is_still_reported_when_the_current_one_is_removed():
    fake = TrailAws(_trail_stack(NEW_TEMPLATE_PARAMS), _package_resources('customer'))
    fake.account.buckets = {'gate-trail-bucket': YOUNG, 'replaced-trail-bucket': YOUNG}
    fake.account.tagged = {bucket_arn('replaced-trail-bucket'): {
        'aws:cloudformation:stack-id': TRAIL_STACK_ID, 'aws:cloudformation:logical-id': 'ProtectionTrailBucket'}}
    report = reaper.tear_down(fake, ('honua-gate-20', '1'), CONFIG)
    assert [item['name'] for item in report.leftovers if item['type'] == 'AWS::S3::Bucket'] == ['replaced-trail-bucket']


def test_a_retained_trail_of_another_stack_is_refused_untouched():
    fake = TrailAws(_trail_stack(NEW_TEMPLATE_PARAMS), _package_resources('customer', 'honua-protection-other'))
    report = reaper.tear_down(fake, ('honua-gate-20', '1'), CONFIG)
    assert 'honua-protection-other' in report.failed[0]['reason']
    assert not set(TRAIL_OPERATIONS) & set(fake.operations())


def test_trail_bucket_is_emptied_in_batches_and_again_when_a_late_log_arrives():
    versions = [{'Key': f'AWSLogs/{index}.json.gz', 'VersionId': f'v{index}'}
                for index in range(DELETE_OBJECTS_BATCH + 1)]
    fake = TrailAws(_trail_stack(NEW_TEMPLATE_PARAMS), _package_resources('customer'),
                    {'versions': versions, 'errors': {'delete-bucket': ['BucketNotEmpty']}})
    report = reaper.tear_down(fake, ('honua-gate-20', '1'), CONFIG)
    batches = [json.loads(call[-1])['Objects'] for call in fake.calls if call[1] == 'delete-objects']
    assert [len(batch) for batch in batches] == [DELETE_OBJECTS_BATCH, 2]
    assert fake.operations().count('delete-bucket') == 2
    assert fake.operations().count('list-object-versions') == 2
    assert report.failed == [] and report.removed_trails[0]['bucket'] == 'gate-trail-bucket'


def test_trail_cleanup_finishes_what_an_earlier_teardown_started():
    fake = TrailAws(_trail_stack(NEW_TEMPLATE_PARAMS), _package_resources('customer'), {'errors': {
        'delete-trail': ['TrailNotFoundException'], 'list-object-versions': ['NoSuchBucket'],
        'delete-bucket': ['NoSuchBucket'],
    }})
    report = reaper.tear_down(fake, ('honua-gate-20', '1'), CONFIG)
    assert report.failed == [] and 'delete-objects' not in fake.operations()


class LaneTrailAws(TrailAws):
    """The same stack as the gate lane role sees it."""

    def __init__(self, trail_stack, resources):
        super().__init__(trail_stack, resources)
        self._as_lane = as_gate_lane(self._answer)


def test_the_lane_role_deletes_the_stack_and_names_the_trail_it_must_leave():
    fake = LaneTrailAws(_trail_stack(NEW_TEMPLATE_PARAMS), _package_resources('customer'))
    report = reaper.tear_down(fake, ('honua-gate-20', '1'), CONFIG)
    assert report.reaped == [{'stack': 'honua-gate-20', 'status': 'DELETE_COMPLETE'}]
    failure, = report.failed
    assert 'trail honua-protection-5f2c and bucket gate-trail-bucket' in failure['reason']
    assert 'AccessDenied' in failure['reason']
    assert failure['failedResources'] == [
        'ProtectionTrail', 'ProtectionTrailBucket', 'ProtectionTrailBucketPolicy', 'StackKey']
    assert report.removed_trails == [] and 'gate-trail-bucket' in reaper.step_summary(report)


def test_a_failed_trail_cleanup_fails_the_teardown(tmp_path, monkeypatch):
    monkeypatch.setenv('HONUA_GATE_CFN_ROLE_ARN', 'cfn-role')
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    fake = TrailAws(_trail_stack(NEW_TEMPLATE_PARAMS), _package_resources('customer'),
                    {'errors': {'delete-trail': ['AccessDeniedException']}})
    monkeypatch.setattr(reaper, 'AwsCliAdapter', lambda config: fake)
    out = tmp_path / 'teardown.json'
    assert reaper.main(['--stack', 'honua-gate-20', '--attempt-id', '1', '--out', str(out)]) == 1
    payload = json.loads(out.read_text())
    assert payload['reaped'] == [{'stack': 'honua-gate-20', 'status': 'DELETE_COMPLETE'}]
    assert 'AccessDeniedException' in payload['failed'][0]['reason']


def _deleted_trail_stack(deleted_at):
    return {**_trail_stack(NEW_TEMPLATE_PARAMS), 'StackStatus': 'DELETE_COMPLETE', 'DeletionTime': deleted_at}


def test_a_rerun_teardown_removes_the_trail_an_earlier_attempt_left_on_its_deleted_stack():
    fake = TrailAws(_deleted_trail_stack(YOUNG), _package_resources('customer'))
    report = reaper.tear_down(fake, ('honua-gate-20', '1'), CONFIG)
    assert report.skipped == [{'stack': 'honua-gate-20', 'reason': 'already deleted'}]
    assert 'delete-stack' not in fake.operations()
    assert ('cloudtrail', 'delete-trail', '--name', 'honua-protection-5f2c') in fake.calls
    assert report.removed_trails[0]['bucket'] == 'gate-trail-bucket' and report.failed == []

    other_attempt = TrailAws(_deleted_trail_stack(YOUNG), _package_resources('customer'))
    report = reaper.tear_down(other_attempt, ('honua-gate-20', '2'), CONFIG)
    assert report.skipped == [{'stack': 'honua-gate-20', 'reason': 'not created'}]
    assert 'delete-trail' not in other_attempt.operations()


def test_the_sweep_retries_the_trail_of_a_recently_deleted_stack_only():
    recent = TrailAws(_deleted_trail_stack(YOUNG), _package_resources('customer'))
    report = run(recent)
    assert report.removed_trails == [
        {'stack': 'honua-gate-20', 'trail': 'honua-protection-5f2c', 'bucket': 'gate-trail-bucket'}]
    assert [item['logicalId'] for item in report.leftovers] == ['StackKey', 'Database'] and report.reaped == []

    old = TrailAws(_deleted_trail_stack((NOW - dt.timedelta(hours=25)).isoformat()), _package_resources('customer'))
    run(old)
    assert 'delete-trail' not in old.operations()

    dry = TrailAws(_deleted_trail_stack(YOUNG), _package_resources('customer'))
    run(dry, dry_run=True)
    assert not set(TRAIL_OPERATIONS) & set(dry.operations())
