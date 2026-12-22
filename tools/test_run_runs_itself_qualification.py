"""Offline unit tests for Runs-Itself qualification proof production and workflow contract."""
from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import zlib

import pytest
import yaml

import emit_live_promise_receipts as emitter
from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError
import run_launch_stack_qualification as ls_driver
import run_runs_itself_qualification as driver
import round_receipts
import runs_itself_aws as ri_aws

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / '.github/workflows/produce-runs-itself-proof.yml'
SHA = 'a' * 40
DIGEST = 'sha256:' + 'b' * 64
LOCK = 'sha256:' + 'c' * 64
AMD64_DIGEST = 'sha256:' + 'd' * 64
ARM64_DIGEST = 'sha256:' + 'e' * 64
IMAGE_REPO = 'ghcr.io/honua-io/honua-server'
IMAGE_REF = f'{IMAGE_REPO}@{DIGEST}'
STACK = 'honua-gate-1'
BUDGET_STACK = 'honua-gate-13'
TAP_URL = 'https://sqs.us-east-1.amazonaws.com/000000000000/honua-gate-1-tap'
HARNESS = 'f' * 40
RUN = '1'
TASK_DEF_ARN = 'arn:aws:ecs:us-east-1:000000000000:task-definition/server:3'


def _receipt_for_row(row: int, recovery: float = 1.5, **overrides) -> dict:
    obs: list[dict] = [{'fault_started_at': '2026-11-28T10:00:00+00:00'}]
    if row == 1:
        obs.append({'service_recovered_without_capacity_change': True})
    if row in driver.RESTORED_ROWS:
        obs.append({'fault_restored': True})
    if row in driver.INCIDENT_FLAGS:
        obs.append({driver.INCIDENT_FLAGS[row]: True, 'zero_mutations_observed': True, 'incident_id': f'incident-{row}'})
    payload = {'row': row, 'executed': True, 'result': 'OBSERVED_EMAIL_AND_INBOX_VERIFICATION_REQUIRED',
               'recovery_minutes': recovery, 'observations': obs}
    if row in driver.UNATTENDED_ROWS:
        payload['person_minutes'] = 0
    return {**payload, **overrides}


def _measurement(**overrides) -> ls_driver.ImageMeasurement:
    return ls_driver.ImageMeasurement(**{
        'image_ref': IMAGE_REF, 'index_digest': DIGEST,
        'platform_digests': {'amd64': AMD64_DIGEST, 'arm64': ARM64_DIGEST},
        'platform_sizes': {'amd64': 250_000_000, 'arm64': 260_000_000},
        'published_aot': True, 'default_image': 'postgis-only', **overrides,
    })


class FakeRunsItselfAws:
    """In-memory AWS control plane covering candidate binding, notifications, and cleanup."""

    def __init__(self) -> None:
        self.confirmed, self.sub_protocol, self.sns_published, self.sns_failed = True, 'email', 2.0, 0.0
        self.tap_confirmed, self.sub_endpoint = True, ''
        self.sqs_sent, self.dlq_count, self.queued_count, self.outbox = 2.0, 0, 0, []
        self.watchdog_mode = {STACK: 'Act', BUDGET_STACK: 'Act'}
        self.attempt = {STACK: RUN, BUDGET_STACK: RUN}
        self.fault = {STACK: 'None', BUDGET_STACK: 'None'}
        self.db_status = {STACK: 'available', BUDGET_STACK: 'available'}
        self.storage_alarm = {STACK: 'OK', BUDGET_STACK: 'OK'}
        self.declared_image = {STACK: IMAGE_REF, BUDGET_STACK: IMAGE_REF}
        self.cpu_arch = {STACK: 'ARM64', BUDGET_STACK: 'ARM64'}
        self.running_digest = {STACK: ARM64_DIGEST, BUDGET_STACK: ARM64_DIGEST}
        self.extra_task_digests: dict[str, list[str]] = {}
        self.fail_describe_stack: str | None = None
        self.unreadable_template = False
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []

    def _state_raw(self) -> str:
        doc = json.dumps({'version': 1, 'actions': [], 'outbox': self.outbox})
        packed = base64.b64encode(zlib.compress(doc.encode())).decode()
        return json.dumps({'zlib_v1': packed})

    def _stack_resources(self, stack_name: str) -> list[dict]:
        rows = (
            ('Cluster', 'AWS::ECS::Cluster', f'cluster-{stack_name}'),
            ('Service', 'AWS::ECS::Service', f'service-{stack_name}'),
            ('ServerTask', 'AWS::ECS::TaskDefinition', f'{TASK_DEF_ARN}-{stack_name}'),
            ('Targets', 'AWS::ElasticLoadBalancingV2::TargetGroup', f'targets-{stack_name}'),
            ('OpsTopic', 'AWS::SNS::Topic', f'arn:aws:sns:us-east-1:000000000000:{stack_name}-operations'),
            ('OpsEvents', 'AWS::SQS::Queue', f'https://sqs.us-east-1.amazonaws.com/000000000000/{stack_name}-ops'),
            ('OpsDeadLetters', 'AWS::SQS::Queue', f'https://sqs.us-east-1.amazonaws.com/000000000000/{stack_name}-dlq'),
            ('WatchdogState', 'AWS::SSM::Parameter', f'/honua/{stack_name}/state'),
            ('Database', 'AWS::RDS::DBInstance', f'db-{stack_name}'),
            ('OpsAlarmDatabaseStorage', 'AWS::CloudWatch::Alarm', f'{stack_name}-ops-DatabaseStorage'),
        )
        return [{'LogicalResourceId': l, 'ResourceType': t, 'PhysicalResourceId': p} for l, t, p in rows]

    def _apply_change_set_params(self, stack: str, raw_params: str) -> None:
        updates = {item['ParameterKey']: item['ParameterValue']
                   for item in json.loads(raw_params) if 'ParameterValue' in item}
        if 'WatchdogMode' in updates:
            self.watchdog_mode[stack] = updates['WatchdogMode']
        if 'QualificationFault' in updates:
            self.fault[stack] = updates['QualificationFault']

    def _handle_cloudformation(self, operation: str, args: tuple[str, ...]) -> dict:
        stack = args[args.index('--stack-name') + 1]
        if operation == 'list-stack-resources':
            return {'StackResourceSummaries': self._stack_resources(stack)}
        if operation == 'describe-stacks':
            if stack == self.fail_describe_stack:
                raise AwsCommandError('aws cloudformation describe-stacks failed (AccessDenied)', 'AccessDenied')
            return {'Stacks': [{'StackName': stack, 'Tags': [{'Key': 'HonuaGateAttempt', 'Value': self.attempt[stack]}],
                                'Parameters': [
                {'ParameterKey': 'WatchdogMode', 'ParameterValue': self.watchdog_mode[stack]},
                {'ParameterKey': 'QualificationFault', 'ParameterValue': self.fault[stack]},
                {'ParameterKey': 'CpuArchitecture', 'ParameterValue': self.cpu_arch[stack]},
                {'ParameterKey': 'ServerImageUri', 'ParameterValue': self.declared_image[stack]},
            ]}]}
        if operation == 'get-template':
            if self.unreadable_template and '--template-stage' in args:
                raise AwsCommandError('aws cloudformation get-template failed (AccessDenied)', 'AccessDenied')
            return {'TemplateBody': {'Resources': {'ServerTask': {'Type': 'AWS::ECS::TaskDefinition', 'Properties': {
                'RequiresCompatibilities': ['FARGATE'], 'NetworkMode': 'awsvpc',
                'RuntimePlatform': {'CpuArchitecture': {'Ref': 'CpuArchitecture'}, 'OperatingSystemFamily': 'LINUX'},
                'ContainerDefinitions': [{'Name': 'honua', 'Essential': True, 'Image': {'Ref': 'ServerImageUri'}}],
            }}}}}
        if operation == 'create-change-set':
            self._apply_change_set_params(stack, args[args.index('--parameters') + 1])
        return {}

    def _handle_ecs(self, operation: str, args: tuple[str, ...]) -> dict:
        stack = args[args.index('--cluster') + 1].removeprefix('cluster-')
        digests = [self.running_digest[stack], *self.extra_task_digests.get(stack, [])]
        if operation == 'describe-services':
            td = f'{TASK_DEF_ARN}-{stack}'
            return {'services': [{
                'serviceName': f'service-{stack}', 'status': 'ACTIVE', 'launchType': 'FARGATE',
                'desiredCount': len(digests), 'runningCount': len(digests), 'pendingCount': 0, 'taskDefinition': td,
                'loadBalancers': [{'targetGroupArn': f'targets-{stack}', 'containerName': 'honua', 'containerPort': 8080}],
                'deployments': [{'status': 'PRIMARY', 'rolloutState': 'COMPLETED', 'taskDefinition': td}],
            }]}
        if operation == 'list-tasks':
            return {'taskArns': [f'task-{stack}-{i}' for i in range(1, len(digests) + 1)]}
        assert operation != 'describe-task-definition'
        return {'tasks': [{
            'taskArn': f'task-{stack}-{i}', 'taskDefinitionArn': f'{TASK_DEF_ARN}-{stack}',
            'launchType': 'FARGATE', 'lastStatus': 'RUNNING', 'desiredStatus': 'RUNNING', 'healthStatus': 'HEALTHY',
            'containers': [{'name': 'honua', 'lastStatus': 'RUNNING', 'healthStatus': 'HEALTHY',
                            'imageDigest': digest}],
        } for i, digest in enumerate(digests, 1)]}

    def _handle_ops(self, operation: str, args: tuple[str, ...]) -> dict:
        if operation == 'list-subscriptions-by-topic':
            arn = 'sub-confirmed' if self.confirmed else 'PendingConfirmation'
            return {'Subscriptions': [{'Protocol': self.sub_protocol, 'SubscriptionArn': arn,
                                       'Endpoint': self.sub_endpoint}]}
        if operation == 'get-metric-statistics':
            metric = args[args.index('--metric-name') + 1]
            vals = {'NumberOfMessagesPublished': self.sns_published,
                    'NumberOfNotificationsFailed': self.sns_failed, 'NumberOfMessagesSent': self.sqs_sent}
            return {'Datapoints': [{'Sum': vals[metric]}]}
        if operation == 'get-queue-attributes':
            waiting = self.dlq_count if args[args.index('--queue-url') + 1].endswith('-dlq') else self.queued_count
            return {'Attributes': {name: str(waiting) for name in args[args.index('--attribute-names') + 1:]}}
        if operation == 'get-parameter':
            return {'Parameter': {'Value': self._state_raw()}}
        if operation == 'describe-db-instances':
            stack = args[args.index('--db-instance-identifier') + 1].removeprefix('db-')
            return {'DBInstances': [{'DBInstanceStatus': self.db_status[stack]}]}
        if operation == 'start-db-instance':
            stack = args[args.index('--db-instance-identifier') + 1].removeprefix('db-')
            self.db_status[stack] = 'available'
        if operation == 'describe-alarms':
            stack = args[args.index('--alarm-names') + 1].removesuffix('-ops-DatabaseStorage')
            return {'MetricAlarms': [{'StateValue': self.storage_alarm[stack]}]}
        if operation == 'set-alarm-state':
            stack = args[args.index('--alarm-names' if '--alarm-names' in args else '--alarm-name') + 1].removesuffix('-ops-DatabaseStorage')
            self.storage_alarm[stack] = 'OK'
        return {}

    def __call__(self, *command: str) -> dict:
        service, operation, *args = command
        self.calls.append((service, operation, tuple(args)))
        if service == 'cloudformation':
            return self._handle_cloudformation(operation, tuple(args))
        if service == 'ecs':
            return self._handle_ecs(operation, tuple(args))
        return self._handle_ops(operation, tuple(args))


def _config(tmp_path: Path, **overrides) -> driver.RunsItselfConfig:
    gate_script = tmp_path / 'gate'
    gate_script.write_text('#!/usr/bin/env python3\n', encoding='utf-8')
    base = {'server_sha': SHA, 'server_digest': DIGEST, 'platform_lock_digest': LOCK,
            'stack_name': STACK, 'budget_stack_name': BUDGET_STACK, 'tap_queue_url': TAP_URL,
            'harness_sha': HARNESS, 'run_id': RUN, 'gate_script': gate_script,
            'artifacts_dir': tmp_path / 'receipts', 'output_dir': tmp_path / 'proof', **overrides}
    return driver.RunsItselfConfig(**base)


NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


class Clock:
    """Each read moves five minutes on, so rows get disjoint notification windows."""

    def __init__(self) -> None:
        self.current = NOW - dt.timedelta(days=1)

    def __call__(self) -> dt.datetime:
        self.current += dt.timedelta(minutes=5)
        return self.current


def _notice(stack: str, message_id: str, at: dt.datetime, **detail) -> dict:
    return {'messageId': message_id, 'topic': f'{stack}-operations', 'timestamp': at.isoformat(), **detail}


class FakeTap:
    """The notification tap: each gate row delivers what the product would send to OpsTopic."""

    def __init__(self) -> None:
        self.clock = Clock()
        self.pending: list[dict] = []
        self.silent_rows: set[int] = set()
        self.unrelated_rows: set[int] = set()
        self.unreadable_rows: set[int] = set()

    def deliver(self, row: int, stack: str) -> None:
        if row in self.silent_rows:
            return
        if row in self.unreadable_rows:
            detail = {}
        elif row in driver.ROW_WATCHDOG_STAGES and row not in self.unrelated_rows:
            detail = {'incidentId': f'incident-{row}', 'stage': driver.ROW_WATCHDOG_STAGES[row]}
        else:
            alarm = 'QueueAge' if row in self.unrelated_rows else driver.ROW_ALARMS.get(row, 'QueueAge')
            detail = {'alarm': f'{stack}-ops-{alarm}', 'state': 'ALARM'}
        self.pending.append(_notice(stack, f'sns-{row}', self.clock.current + dt.timedelta(seconds=1), **detail))

    def read(self, sink: list[dict]) -> None:
        sink.extend(self.pending)
        self.pending = []


def _fake_gate_runner(overrides: dict[int, dict] | None = None, fail_row: int | None = None,
                      tap: FakeTap | None = None):
    invoked: list[tuple[int, str]] = []

    def runner(cmd: list[str]) -> subprocess.CompletedProcess:
        row, stack = int(cmd[cmd.index('run') + 1]), cmd[cmd.index('--stack') + 1]
        out_dir = Path(cmd[cmd.index('--artifacts') + 1])
        invoked.append((row, stack))
        if tap is not None:
            tap.deliver(row, stack)
        if row == fail_row:
            failed = _receipt_for_row(row, result='FAILED', error={'type': 'RuntimeError', 'message': 'row broke'})
            (out_dir / f'row-{row}-{stack}-20261128T100000000000Z.json').write_text(json.dumps(failed), encoding='utf-8')
            return subprocess.CompletedProcess(cmd, 1, '', 'Traceback: gate failure detail')
        payload = (overrides or {}).get(row, _receipt_for_row(row, recovery=round(1.0 + row * 0.25, 2)))
        if payload is not None:
            (out_dir / f'row-{row}-{stack}-20261128T100000000000Z.json').write_text(json.dumps(payload), encoding='utf-8')
        return subprocess.CompletedProcess(cmd, 0, '', '')

    return runner, invoked


def _deps(aws: FakeRunsItselfAws, runner, tap: FakeTap | None = None, **overrides) -> driver.RunsItselfDeps:
    tap = tap or FakeTap()
    return driver.RunsItselfDeps(**{
        'aws': aws, 'inspect_image': lambda _cfg: _measurement(), 'run_gate': runner,
        'verify_notifications': ri_aws.verify_row_notifications, 'utc_now': tap.clock,
        'read_tap': tap.read, 'email_confirmed': lambda: aws.confirmed, 'tap_confirmed': lambda: aws.tap_confirmed,
        'sleep': lambda _s: None, **overrides,
    })


def _run(tmp_path, aws=None, tap=None, **runner_args):
    aws = aws or FakeRunsItselfAws()
    tap = tap or FakeTap()
    runner, invoked = _fake_gate_runner(tap=tap, **runner_args)
    config = _config(tmp_path)
    return driver.run_qualification(config, _deps(aws, runner, tap)), invoked, config


@pytest.fixture
def traceable_inbox(monkeypatch):
    """Every row's event can be followed into the ops inbox, so the rest of the proof decides the verdict."""
    monkeypatch.setattr(driver, '_verify_inbox', lambda _row, _scope, _deps: [])


UNTRACEABLE_ROWS = ('operates-1', 'operates-4', 'operates-5', 'operates-6', 'operates-10')


def test_rows_whose_event_cannot_be_followed_into_the_inbox_are_not_verified(tmp_path, monkeypatch):
    aws = FakeRunsItselfAws()
    aws.sqs_sent = 50.0
    proof, _, _ = _run(tmp_path, aws=aws)
    unverified = {key: entry for key, entry in proof['rows'].items() if entry['status'] != 'PASS'}
    assert proof['status'] == 'FAIL' and tuple(unverified) == UNTRACEABLE_ROWS
    for entry in unverified.values():
        assert (entry['status'], entry['inboxVerified']) == ('NOT_VERIFIED', False)
        assert driver.INBOX_UNTRACEABLE in entry['error']
    assert proof['rows']['operates-12-notify']['inboxIncidentIds'] == ['incident-12']
    assert '| operates-4 | NOT_VERIFIED |' in driver.summary_markdown(proof)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as rejected:
        emitter.main(['runs-itself', '--proof-dir', 'proof', '--server-sha', SHA, '--server-digest', DIGEST,
                      '--lock-digest', LOCK, '--out', 'emitted'])
    assert rejected.value.code == 1


@pytest.mark.parametrize('field,value', [
    ('outbox', [{'event': {}, 'sns': True, 'sqs': False}]), ('outbox', None), ('outbox', 'unreadable'),
    ('dlq_count', 1), ('dlq_count', None), ('dlq_count', 'unreadable'),
    ('queued_count', 1), ('queued_count', None), ('queued_count', 'unreadable'),
])
def test_an_undelivered_or_unreadable_inbox_is_not_verified(tmp_path, field, value):
    aws = FakeRunsItselfAws()

    def break_after_topic_check(client, stack, window):
        evidence = ri_aws.verify_row_notifications(client, stack, window)
        setattr(aws, field, value)
        return evidence
    tap = FakeTap()
    runner, _ = _fake_gate_runner(tap=tap)
    deps = _deps(aws, runner, tap, verify_notifications=break_after_topic_check)
    entry = driver.run_qualification(_config(tmp_path), deps, (12,))['rows']['operates-12-notify']
    assert (entry['status'], entry['inboxVerified']) == ('NOT_VERIFIED', False)
    assert entry['notificationVerified'] is True and 'inboxIncidentIds' not in entry


def test_a_message_dead_lettered_while_the_queue_drains_is_not_delivered():
    aws = FakeRunsItselfAws()

    def dead_letters_on_queue_read(*command):
        if command[1] == 'get-queue-attributes' and command[3].endswith('-ops'):
            aws.dlq_count = 1
        return aws(*command)
    with pytest.raises(ObservationError, match='OpsDeadLetters contains undelivered'):
        ri_aws.verify_inbox_clean(dead_letters_on_queue_read, STACK)


def test_a_queue_count_that_lags_behind_an_unread_message_is_not_verified(tmp_path):
    aws, tap, waited = FakeRunsItselfAws(), FakeTap(), []

    def counts_lag_one_minute(client, stack):
        aws.queued_count = 1 if sum(waited) >= 60 else 0
        ri_aws.verify_inbox_clean(client, stack)
    runner, _ = _fake_gate_runner(tap=tap)
    deps = _deps(aws, runner, tap, verify_inbox=counts_lag_one_minute, sleep=waited.append)
    entry = driver.run_qualification(_config(tmp_path), deps, (2,))['rows']['operates-2']
    assert (entry['status'], entry['inboxVerified']) == ('NOT_VERIFIED', False)


def test_a_queue_that_empties_only_after_settling_must_settle_again(tmp_path):
    aws, tap, waited = FakeRunsItselfAws(), FakeTap(), []

    def dead_letter_count_lags_the_drain(client, stack):
        elapsed = sum(waited)
        aws.queued_count = 1 if 60 <= elapsed < 100 else 0
        aws.dlq_count = 1 if elapsed >= 160 else 0
        ri_aws.verify_inbox_clean(client, stack)
    runner, _ = _fake_gate_runner(tap=tap)
    deps = _deps(aws, runner, tap, verify_inbox=dead_letter_count_lags_the_drain, sleep=waited.append)
    entry = driver.run_qualification(_config(tmp_path), deps, (2,))['rows']['operates-2']
    assert (entry['status'], entry['inboxVerified']) == ('NOT_VERIFIED', False)


@pytest.mark.parametrize('queue', ['-ops', '-dlq'])
@pytest.mark.parametrize('state', ['ApproximateNumberOfMessages', 'ApproximateNumberOfMessagesNotVisible',
                                   'ApproximateNumberOfMessagesDelayed'])
def test_a_message_in_any_state_keeps_a_queue_from_counting_as_empty(queue, state):
    aws = FakeRunsItselfAws()

    def one_message(*command):
        response = aws(*command)
        if command[1] == 'get-queue-attributes' and command[3].endswith(queue) and state in response['Attributes']:
            response['Attributes'][state] = '1'
        return response
    with pytest.raises(ObservationError):
        ri_aws.verify_inbox_clean(one_message, STACK)


def test_two_failed_receives_leave_time_for_the_inbox_to_drain(tmp_path):
    aws, tap, waited = FakeRunsItselfAws(), FakeTap(), []

    def drains_after_four_minutes(client, stack):
        aws.queued_count = 1 if sum(waited) < 240 else 0
        ri_aws.verify_inbox_clean(client, stack)
    runner, _ = _fake_gate_runner(tap=tap)
    deps = _deps(aws, runner, tap, verify_inbox=drains_after_four_minutes, sleep=waited.append)
    entry = driver.run_qualification(_config(tmp_path), deps, (2,))['rows']['operates-2']
    assert entry['status'] == 'PASS'


def test_an_outbox_that_drains_while_polling_is_verified(tmp_path):
    aws, tap = FakeRunsItselfAws(), FakeTap()
    checks = []

    def drains_on_second_read(client, stack):
        checks.append(stack)
        aws.outbox = [{'event': {}, 'sns': True, 'sqs': False}] if len(checks) == 1 else []
        ri_aws.verify_inbox_clean(client, stack)
    runner, _ = _fake_gate_runner(tap=tap)
    deps = _deps(aws, runner, tap, verify_inbox=drains_on_second_read)
    entry = driver.run_qualification(_config(tmp_path), deps, (2,))['rows']['operates-2']
    assert entry['status'] == 'PASS' and entry['inboxIncidentIds'] == ['incident-2'] and len(checks) == 3


@pytest.mark.parametrize('row', sorted({*driver.ROW_ALARMS, *driver.ROW_WATCHDOG_STAGES}))
@pytest.mark.parametrize('kind', ['silent_rows', 'unrelated_rows', 'unreadable_rows'])
def test_a_row_without_its_own_notice_fails_although_the_queue_took_events(tmp_path, row, kind):
    tap = FakeTap()
    getattr(tap, kind).add(row)
    proof, _, _ = _run(tmp_path, tap=tap)
    entry = proof['rows'][driver.ROW_TO_OPERATES_ID[row]]
    assert entry['status'] == 'FAIL' and 'notice for this fault reached the notification tap' in entry['error']
    assert entry['inboxVerified'] is False and 'notificationVerified' not in entry


def test_a_receipt_that_does_not_date_its_fault_fails_the_row(tmp_path):
    undated = _receipt_for_row(2)
    undated['observations'][0].pop('fault_started_at')
    proof, _, _ = _run(tmp_path, overrides={2: undated})
    assert proof['rows']['operates-2']['status'] == 'FAIL'
    assert 'no fault_started_at' in proof['rows']['operates-2']['error']


def test_round_trip_emits_proof_and_all_21_receipts_plus_release_notes(tmp_path, monkeypatch, traceable_inbox):
    proof, invoked, config = _run(tmp_path)

    assert dict(invoked)[3] == BUDGET_STACK
    assert all(stack == STACK for row, stack in invoked if row != 3)
    assert proof['status'] == 'PASS' and proof['harnessSha'] == HARNESS and proof['emailSubscriptionConfirmed']
    assert proof['unattendedPersonMinutes'] == 0 and tuple(proof['rows'].keys()) == emitter.OPERATES_IDS
    assert proof['rows']['operates-12-notify']['snsMessageIds'] == ['sns-12']
    assert proof['rows']['operates-12-notify']['recoveryMinutes'] == 4.0
    encoded = (config.output_dir / 'runs-itself-proof.json').read_text(encoding='utf-8')
    assert '000000000000' not in encoded and 'arn:aws:' not in encoded

    monkeypatch.chdir(tmp_path)
    assert emitter.main([
        'runs-itself', '--proof-dir', 'proof', '--server-sha', SHA,
        '--server-digest', DIGEST, '--lock-digest', LOCK, '--out', 'emitted',
    ]) == 0
    emitted_dir = tmp_path / 'emitted'
    assert len(list(emitted_dir.glob('*.json'))) == 21
    notes = (emitted_dir / 'release-notes.md').read_text(encoding='utf-8')
    assert '<!-- honua-outcome:unattended-person --> 0 minutes' in notes
    assert '<!-- honua-outcome:recovery-operates-12-notify --> 4.0 minutes' in notes


@pytest.mark.parametrize('case', [
    ('declared_image', STACK, f'{IMAGE_REPO}@sha256:' + '9' * 64, 'task definition image'),
    ('running_digest', BUDGET_STACK, 'sha256:' + '8' * 64, 'running tasks do not match'),
    ('running_digest', STACK, AMD64_DIGEST, 'running tasks do not match'),
])
def test_mismatched_deployed_candidate_fails_before_running_gate(tmp_path, case):
    field, target_stack, bad_value, pattern = case
    aws = FakeRunsItselfAws()
    getattr(aws, field)[target_stack] = bad_value
    runner, invoked = _fake_gate_runner()
    with pytest.raises(ObservationError, match=pattern):
        driver.run_qualification(_config(tmp_path), _deps(aws, runner))
    assert not invoked


@pytest.mark.parametrize('arch,digest,expected', [
    ('X86_64', DIGEST, AMD64_DIGEST),
    ('X86_64', AMD64_DIGEST, AMD64_DIGEST),
    ('ARM64', DIGEST, ARM64_DIGEST),
    ('ARM64', ARM64_DIGEST, ARM64_DIGEST),
])
def test_verify_stack_candidate_binding_accepts_child_or_index_digest(arch, digest, expected):
    aws = FakeRunsItselfAws()
    aws.cpu_arch[STACK] = arch
    aws.running_digest[STACK] = digest
    candidate = {'server_digest': DIGEST, 'platform_digests': {'amd64': AMD64_DIGEST, 'arm64': ARM64_DIGEST}}
    result = ri_aws.verify_stack_candidate_binding(aws, STACK, candidate)
    assert result['resolvedPlatformImageDigest'] == expected


@pytest.mark.parametrize('arch,digests', [
    ('X86_64', [ARM64_DIGEST]),
    ('X86_64', ['sha256:' + '8' * 64]),
    ('X86_64', [AMD64_DIGEST, DIGEST]),
    ('ARM64', [AMD64_DIGEST]),
    ('ARM64', ['sha256:' + '8' * 64]),
])
def test_verify_stack_candidate_binding_rejects_wrong_arch_mixed_or_unrelated(arch, digests):
    aws = FakeRunsItselfAws()
    aws.cpu_arch[STACK] = arch
    aws.running_digest[STACK] = digests[0]
    if len(digests) > 1:
        aws.extra_task_digests[STACK] = digests[1:]
    candidate = {'server_digest': DIGEST, 'platform_digests': {'amd64': AMD64_DIGEST, 'arm64': ARM64_DIGEST}}
    with pytest.raises(ObservationError, match='running tasks do not match'):
        ri_aws.verify_stack_candidate_binding(aws, STACK, candidate)


def test_a_failing_row_is_reported_and_every_later_row_still_runs(tmp_path, traceable_inbox):
    proof, invoked, config = _run(tmp_path, fail_row=2)
    assert [row for row, _ in invoked] == list(driver.REQUIRED_ROWS)
    failed = proof['rows']['operates-2']
    assert proof['status'] == 'FAIL' and failed['status'] == 'FAIL' and failed['exitCode'] == 1
    assert failed['harnessError'] == {'type': 'RuntimeError', 'message': 'row broke'}
    assert 'gate failure detail' in failed['stderrTail'] and 'exit code 1' in failed['error']
    assert failed['recoveryMinutes'] == 1.5
    assert (config.artifacts_dir / 'row-2' / 'gate-stderr.txt').read_text() == 'Traceback: gate failure detail'
    assert all(entry['status'] == 'PASS' for key, entry in proof['rows'].items() if key != 'operates-2')
    assert proof['unattendedPersonMinutes'] == 0


def test_notify_only_rows_need_the_notice_of_the_incident_their_receipt_names(tmp_path):
    other_incident = _receipt_for_row(12)
    other_incident['observations'][-1]['incident_id'] = 'incident-of-another-fault'
    proof, _, _ = _run(tmp_path, overrides={12: other_incident})
    assert proof['rows']['operates-12-notify']['status'] == 'FAIL'
    assert 'No needs_person notice' in proof['rows']['operates-12-notify']['error']
    assert proof['rows']['operates-11']['status'] == 'PASS'


def test_deployment_rows_and_sub_alarm_recovery_owe_no_page(tmp_path, traceable_inbox):
    tap = FakeTap()
    tap.silent_rows.update({1, 5, 6})
    sub_alarm = _receipt_for_row(1, result='OBSERVED_SUB_ALARM_RECOVERY')
    sub_alarm['observations'].append({'recovered_before_alarm': True})
    proof, _, _ = _run(tmp_path, tap=tap, overrides={1: sub_alarm})
    assert proof['status'] == 'PASS'
    for row_id in ('operates-1', 'operates-5', 'operates-6'):
        assert proof['rows'][row_id]['snsMessageIds'] == [] and proof['rows'][row_id]['notificationVerified'] is False


def test_sub_alarm_recovery_does_not_excuse_the_inbox(tmp_path):
    sub_alarm = _receipt_for_row(1, result='OBSERVED_SUB_ALARM_RECOVERY')
    sub_alarm['observations'].append({'recovered_before_alarm': True})
    proof, _, _ = _run(tmp_path, overrides={1: sub_alarm})
    entry = proof['rows']['operates-1']
    assert (entry['status'], entry['inboxVerified']) == ('NOT_VERIFIED', False)


def test_corrupt_watchdog_state_is_an_observation_error():
    corrupt = base64.b64encode(b'not a zlib stream').decode()
    with pytest.raises(ObservationError, match='Corrupt watchdog state'):
        ri_aws.decode_watchdog_state(json.dumps({'zlib_v1': corrupt}))


def test_an_rc_proof_needs_the_confirmed_tap_not_a_person_confirming_the_email(tmp_path, traceable_inbox):
    aws = FakeRunsItselfAws()
    aws.confirmed = False
    proof, _, _ = _run(tmp_path, aws=aws)
    assert proof['status'] == 'PASS' and proof['releaseTier'] == 'rc'
    assert proof['notificationTapConfirmed'] is True and proof['emailSubscriptionConfirmed'] is False


def test_unredacted_tap_notice_fails_the_row(tmp_path):
    class LeakyTap(FakeTap):
        def deliver(self, row: int, stack: str) -> None:
            super().deliver(row, stack)
            if row == 10 and self.pending:
                self.pending[-1]['detail'] = 'arn:aws:sns:us-east-1:000000000000:leak'

    proof, _, _ = _run(tmp_path, tap=LeakyTap())
    assert proof['status'] == 'FAIL'
    assert 'unredacted' in proof['rows']['operates-10']['error']


def test_an_unconfirmed_tap_fails_the_proof_but_reports_every_row(tmp_path, traceable_inbox):
    aws = FakeRunsItselfAws()
    aws.tap_confirmed = False
    proof, _, _ = _run(tmp_path, aws=aws)
    assert proof['status'] == 'FAIL' and proof['notificationTapConfirmed'] is False
    assert all(entry['status'] == 'PASS' for entry in proof['rows'].values())


def test_a_ga_proof_still_needs_the_confirmed_operations_email(tmp_path, traceable_inbox):
    aws = FakeRunsItselfAws()
    aws.confirmed = False
    tap = FakeTap()
    runner, _ = _fake_gate_runner(tap=tap)
    config = dataclasses.replace(_config(tmp_path), release_tier='ga')
    proof = driver.run_qualification(config, _deps(aws, runner, tap))
    assert proof['status'] == 'FAIL' and proof['releaseTier'] == 'ga'


def test_tap_subscription_must_be_the_confirmed_sqs_endpoint_of_the_run_queue():
    aws = FakeRunsItselfAws()
    aws.sub_protocol = 'sqs'
    aws.sub_endpoint = 'arn:aws:sqs:us-east-1:000000000000:honua-gate-1-tap'
    assert ri_aws.tap_subscription_confirmed(aws, 'topic', TAP_URL) is True
    aws.sub_endpoint = 'arn:aws:sqs:us-east-1:000000000000:someone-else'
    assert ri_aws.tap_subscription_confirmed(aws, 'topic', TAP_URL) is False
    aws.sub_endpoint = 'arn:aws:sqs:us-east-1:000000000000:honua-gate-1-tap'
    aws.confirmed = False
    assert ri_aws.tap_subscription_confirmed(aws, 'topic', TAP_URL) is False
    aws.sub_protocol = 'email'
    aws.confirmed = True
    assert ri_aws.tap_subscription_confirmed(aws, 'topic', TAP_URL) is False


def test_missing_receipt_evidence_fails_only_that_row(tmp_path, traceable_inbox):
    no_incident = _receipt_for_row(11)
    no_incident['observations'][-1].pop('incident_id')
    proof, _, _ = _run(tmp_path, overrides={11: no_incident, 4: None})
    assert 'incident id' in proof['rows']['operates-11']['error']
    assert 'Expected exactly one receipt for row 4' in proof['rows']['operates-4']['error']
    assert proof['rows']['operates-5']['status'] == 'PASS'


@pytest.mark.parametrize('field,value,pattern', [
    ('tap_queue_url', 'https://sqs.us-east-1.amazonaws.com/000000000000/other', 'tap_queue_url'),
    ('harness_sha', 'trunk', 'harness_sha'),
    ('budget_stack_name', STACK, 'budget_stack_name must differ'),
    ('stack_name', 'production', 'stack_name must match'),
])
def test_invalid_inputs_fail_closed_before_running_gate(tmp_path, field, value, pattern):
    runner, invoked = _fake_gate_runner()
    with pytest.raises(ObservationError, match=pattern):
        driver.run_qualification(_config(tmp_path, **{field: value}), _deps(FakeRunsItselfAws(), runner))
    assert not invoked


def test_tap_notices_carry_message_ids_incidents_and_alarms_without_account_details():
    watchdog = ri_aws.tap_notice({
        'Type': 'Notification', 'MessageId': 'm-1', 'Timestamp': '2026-12-10T08:00:00.000Z',
        'TopicArn': 'arn:aws:sns:us-east-1:000000000000:honua-gate-1-operations',
        'Message': json.dumps({'detail': {'incidentId': 'i-1', 'stage': 'needs_person'}}),
    })
    alarm = ri_aws.tap_notice({
        'Type': 'Notification', 'MessageId': 'm-2', 'Timestamp': '2026-12-10T08:00:30.000Z',
        'TopicArn': 'arn:aws:sns:us-east-1:000000000000:honua-gate-1-operations',
        'Message': json.dumps({'AlarmName': 'honua-gate-1-ops-SiteDown', 'NewStateValue': 'ALARM'}),
    })
    assert watchdog == {'messageId': 'm-1', 'topic': 'honua-gate-1-operations',
                        'timestamp': '2026-12-10T08:00:00.000Z', 'incidentId': 'i-1', 'stage': 'needs_person'}
    assert alarm['alarm'] == 'honua-gate-1-ops-SiteDown' and '000000000000' not in json.dumps(alarm)
    start = dt.datetime(2026, 12, 10, 8, 0, tzinfo=dt.timezone.utc)
    window = (start, start + dt.timedelta(minutes=1))
    assert ri_aws.notices_in_window([watchdog, alarm], 'honua-gate-1', window) == [watchdog, alarm]
    assert ri_aws.notices_in_window([watchdog], 'honua-gate-13', window) == []
    with pytest.raises(ObservationError):
        ri_aws.tap_notice({'Type': 'SubscriptionConfirmation'})


def test_drain_tap_deletes_every_received_message():
    calls = []
    batches = [[{'Body': json.dumps({'Type': 'Notification', 'MessageId': 'm-1', 'Message': 'plain'}),
                 'ReceiptHandle': 'r-1'},
                {'Body': 'not json', 'ReceiptHandle': 'r-2'},
                {'Body': json.dumps({'Type': 'Notification', 'MessageId': 'm-3'}), 'ReceiptHandle': 'r-3'}], []]

    def aws(*command):
        calls.append(command)
        if command[1] == 'receive-message':
            return {'Messages': batches.pop(0)}
        if command[-1] == 'r-3':
            raise AwsCommandError('aws sqs delete-message failed')
        return {}

    sink: list[dict] = []
    with pytest.raises(AwsCommandError):
        ri_aws.drain_tap(aws, TAP_URL, sink)
    assert [item['messageId'] for item in sink] == ['m-1', 'm-3']
    assert ('sqs', 'delete-message', '--queue-url', TAP_URL, '--receipt-handle', 'r-2') in calls


def test_email_subscription_must_be_a_confirmed_email_not_the_tap():
    aws = FakeRunsItselfAws()
    aws.sub_protocol = 'sqs'
    assert ri_aws.email_subscription_confirmed(aws, 'topic') is False
    aws.sub_protocol = 'email'
    assert ri_aws.email_subscription_confirmed(aws, 'topic') is True
    aws.confirmed = False
    assert ri_aws.email_subscription_confirmed(aws, 'topic') is False


def test_summary_lists_each_row_with_recovery_minutes_and_failure(tmp_path):
    proof, _, _ = _run(tmp_path, fail_row=5)
    text = driver.summary_markdown(proof)
    assert '**FAIL**' in text and '| operates-5 | FAIL |' in text and '| operates-12-notify | PASS | 4.0 | 1 |' in text


def test_main_reads_install_output_and_exits_nonzero_on_a_failed_proof(tmp_path, monkeypatch):
    stacks = tmp_path / 'stacks.json'
    stacks.write_text(json.dumps({'runId': RUN, 'primary': STACK, 'budget': BUDGET_STACK, 'tap': 'honua-gate-1-tap',
                                  'tapQueueUrl': TAP_URL}))
    captured = {}

    def fake_run(config, deps, rows):
        captured['config'] = config
        return {'status': 'FAIL', 'serverSha': SHA, 'harnessSha': HARNESS, 'emailSubscriptionConfirmed': True,
                'notificationTapConfirmed': True, 'releaseTier': 'rc', 'rows': {}}

    monkeypatch.setattr(driver, 'run_qualification', fake_run)
    monkeypatch.setattr(driver, 'make_aws_client', lambda region: FakeRunsItselfAws())
    summary = tmp_path / 'summary.md'
    assert driver.main(['--server-sha', SHA, '--server-digest', DIGEST, '--platform-lock-digest', LOCK,
                        '--stacks', str(stacks), '--harness-sha', HARNESS, '--gate-script', str(tmp_path / 'gate'),
                        '--artifacts', str(tmp_path / 'r'), '--out', str(tmp_path / 'p'),
                        '--summary', str(summary)]) == 1
    assert captured['config'].budget_stack_name == BUDGET_STACK and captured['config'].tap_queue_url == TAP_URL
    assert captured['config'].run_id == RUN
    assert '**FAIL**' in summary.read_text()


def test_workflow_installs_fresh_stacks_pins_the_harness_and_always_tears_down():
    document = yaml.safe_load(WORKFLOW_PATH.read_text(encoding='utf-8'))
    triggers = document.get('on') or document.get(True)
    inputs = triggers['workflow_dispatch']['inputs']
    assert set(inputs) == {'server_sha', 'server_digest', 'platform_lock_digest', 'candidate_ref', 'harness_commit',
                           'release_tier'}
    assert inputs['release_tier']['default'] == 'rc'
    steps = {step.get('name'): step for step in document['jobs']['produce']['steps']}
    text = WORKFLOW_PATH.read_text(encoding='utf-8')
    assert 'HONUA_GATE_RUNS_ITSELF_STACK' not in text and 'cleanup-only' not in text
    assert 'tools/runs_itself_install.py install' in steps['Install fresh default Launch Stacks and the notification tap']['run']
    teardown = steps['Tear down every stack this run created']
    assert teardown['if'] == "always() && steps.install.outcome != 'skipped'"
    for name in ('Assume release gate OIDC role for teardown', 'Assume gate lane role for teardown'):
        assert steps[name]['if'] == teardown['if']
    first = steps['Run Runs-Itself rows 1-6 and verify delivered notifications']
    second = steps['Run Runs-Itself rows 9-12, verify delivered notifications and write the proof']
    assert '--rows 1,2,3,4,5,6' in first['run'] and '--rows 9,10,11,12' in second['run']
    assert second['if'] == steps['Renew the Runs-Itself role for the remaining rows']['if'] == (
        "always() && steps.install.outcome == 'success'")
    assert '--harness-sha "$HARNESS_SHA"' in second['run']
    assert 'merge-base --is-ancestor' in steps['Pin the installer harness commit']['run']
    assert 'git -C harness rev-parse HEAD' in steps['Pin the installer harness commit']['run']
    upload = steps['Upload Runs-Itself qualification proof']
    assert upload['if'].startswith('always()')
    assert document['jobs']['produce']['environment'] == 'gate'


def test_rows_split_across_steps_merge_into_one_proof(tmp_path, traceable_inbox):
    aws, tap = FakeRunsItselfAws(), FakeTap()
    runner, invoked = _fake_gate_runner(tap=tap)
    config = _config(tmp_path)
    partial = driver.run_qualification(config, _deps(aws, runner, tap), (1, 2, 3, 4, 5, 6))
    assert partial['status'] == 'PARTIAL' and not (config.output_dir / 'runs-itself-proof.json').exists()
    sleeps: list[float] = []
    ended = dt.datetime.fromisoformat(partial['rows']['operates-6']['endedAt'])
    tap.clock.current = ended.replace(second=0) - dt.timedelta(minutes=5)
    proof = driver.run_qualification(config, _deps(aws, runner, tap, sleep=sleeps.append), (9, 10, 11, 12))
    assert sleeps and sleeps[0] > 0
    assert proof['status'] == 'PASS' and tuple(proof['rows']) == emitter.OPERATES_IDS
    assert [row for row, _ in invoked] == list(driver.REQUIRED_ROWS)
    assert not (config.output_dir / driver.PARTIAL_ROWS).exists()


def test_install_identity_comes_from_the_stacks_not_the_driver(tmp_path, traceable_inbox):
    aws = FakeRunsItselfAws()
    aws.attempt[BUDGET_STACK] = '99'
    proof, _, _ = _run(tmp_path, aws=aws)
    assert proof['freshInstall'] is False and proof['status'] == 'FAIL'
    aws = FakeRunsItselfAws()
    aws.watchdog_mode[STACK] = 'NotifyOnly'
    (tmp_path / 'b').mkdir()
    proof, _, _ = _run(tmp_path / 'b', aws=aws)
    assert proof['watchdogMode'] == 'NotifyOnly' and proof['status'] == 'FAIL'


def test_proof_records_the_hash_of_the_template_the_primary_stack_was_created_from(tmp_path):
    aws = FakeRunsItselfAws()
    proof, _, _ = _run(tmp_path, aws=aws)
    expected = round_receipts.deployed_template_sha256(aws._handle_cloudformation('get-template', ('--stack-name', STACK)))
    assert proof['templateSha256'] == expected
    assert ('cloudformation', 'get-template', ('--stack-name', STACK, '--template-stage', 'Original')) in aws.calls
    assert round_receipts.runs_itself_observed(proof)['templateSha256'] == expected


def test_an_unreadable_template_leaves_the_identity_absent_rather_than_guessed(tmp_path):
    aws = FakeRunsItselfAws()
    aws.unreadable_template = True
    proof, _, _ = _run(tmp_path, aws=aws)
    assert 'templateSha256' not in proof
    assert 'templateSha256' not in round_receipts.runs_itself_observed(proof)
    assert driver.installed_template_identity(lambda *_: {'TemplateBody': ''}, STACK) == {}


def test_notices_from_before_the_fault_or_alarms_returning_to_ok_do_not_count():
    receipt = _receipt_for_row(10)
    receipt['observations'][0]['fault_started_at'] = '2026-12-10T08:00:00+00:00'

    def site_down(minute: int, state: str) -> dict:
        at = dt.datetime(2026, 12, 10, 8, 0, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=minute)
        return _notice(STACK, f'{state}-{minute}', at, alarm=f'{STACK}-ops-SiteDown', state=state)
    early, ok, alarm = site_down(-1, 'ALARM'), site_down(1, 'OK'), site_down(2, 'ALARM')
    with pytest.raises(ri_aws.MetricPendingError):
        driver._required_notices(10, receipt, (STACK, [early, ok]))
    assert driver._required_notices(10, receipt, (STACK, [early, ok, alarm])) == [alarm]


def test_failure_text_in_the_public_proof_is_redacted(tmp_path):
    def runner(cmd):
        row, stack = int(cmd[cmd.index('run') + 1]), cmd[cmd.index('--stack') + 1]
        out_dir = Path(cmd[cmd.index('--artifacts') + 1])
        error = {'type': 'CalledProcessError', 'message':
                 f'aws ecs stop-task --cluster arn:aws:ecs:us-east-1:123456789012:cluster/{stack} failed'}
        (out_dir / f'row-{row}-{stack}-1.json').write_text(json.dumps(_receipt_for_row(row, result='FAILED', error=error)))
        return subprocess.CompletedProcess(cmd, 1, '', 'queue https://sqs.us-east-1.amazonaws.com/123456789012/q account 123456789012')

    config = _config(tmp_path)
    driver.run_qualification(config, _deps(FakeRunsItselfAws(), runner))
    encoded = (config.output_dir / 'runs-itself-proof.json').read_text()
    assert '123456789012' not in encoded and 'arn:aws' not in encoded and 'https://sqs' not in encoded
    assert '<redacted>' in encoded
