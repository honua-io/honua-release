"""A runs-itself row counts the ops inbox as verified only on evidence of its own fault."""
from __future__ import annotations

import base64
import json

import pytest

import emit_live_promise_receipts as emitter
from launch_stack_observations import ObservationError
import run_runs_itself_qualification as driver
import runs_itself_aws as ri_aws
from test_run_runs_itself_qualification import (
    DIGEST, LOCK, SHA, STACK, FakeRunsItselfAws, FakeTap, _config, _deps, _fake_gate_runner, _receipt_for_row, _run,
)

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



def test_a_queue_that_keeps_refilling_is_given_up_within_ten_minutes(tmp_path):
    aws, tap, waited, reads = FakeRunsItselfAws(), FakeTap(), [], []

    def refills_after_every_empty_read(client, stack):
        reads.append(stack)
        aws.queued_count = 1 if len(reads) % 2 == 0 else 0
        ri_aws.verify_inbox_clean(client, stack)
    runner, _ = _fake_gate_runner(tap=tap)
    deps = _deps(aws, runner, tap, verify_inbox=refills_after_every_empty_read, sleep=waited.append)
    entry = driver.run_qualification(_config(tmp_path), deps, (2,))['rows']['operates-2']
    assert entry['status'] == 'NOT_VERIFIED' and sum(waited) <= 600


def test_two_failed_receives_and_a_snapshot_leave_time_for_the_inbox_to_drain(tmp_path):
    aws, tap, waited = FakeRunsItselfAws(), FakeTap(), []

    def drains_after_four_minutes(client, stack):
        aws.queued_count = 1 if sum(waited) < 240 or sum(waited) == 300 else 0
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
    assert entry['status'] == 'PASS' and entry['inboxIncidentIds'] == ['incident-2'] and len(checks) == 5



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
