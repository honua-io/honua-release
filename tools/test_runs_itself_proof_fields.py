"""Every field of the Runs-Itself proof follows the stack, the run or the row it reports."""
from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

import candidate_lock_fake as candidate_lock
import run_runs_itself_qualification as driver
from report_fields import fields, moved_fields
from test_run_runs_itself_qualification import (  # noqa: F401 - traceable_inbox is a fixture
    BUDGET_STACK, STACK, FakeRunsItselfAws, FakeTap, _config, _deps, _fake_gate_runner, _receipt_for_row,
    traceable_inbox,
)

OTHER_DIGEST = 'sha256:' + '9' * 64
STACK_CHANGES = {
    'installed by another run': (lambda aws: aws.attempt.update({STACK: '2'}), {'freshInstall', 'status'}),
    'budget stack installed by another run':
        (lambda aws: aws.attempt.update({BUDGET_STACK: '2'}), {'freshInstall', 'status'}),
    'watchdog only notifies': (lambda aws: aws.watchdog_mode.update({STACK: 'NotifyOnly'}), {'watchdogMode', 'status'}),
    'watchdog left to an unreadable setting':
        (lambda aws: (aws.watchdog_mode.update({STACK: 'Auto'}), setattr(aws, 'resolved_watchdog_mode', None)),
         {'watchdogMode', 'status'}),
    'tap subscription unconfirmed':
        (lambda aws: setattr(aws, 'tap_confirmed', False), {'notificationTapConfirmed', 'status'}),
    'email subscription unconfirmed': (lambda aws: setattr(aws, 'confirmed', False), {'emailSubscriptionConfirmed'}),
    'template unreadable': (lambda aws: setattr(aws, 'unreadable_template', True), {'templateSha256'}),
}
CONFIG_CHANGES = {
    'server_sha': ('9' * 40, {'serverSha'}),
    'platform_lock_digest': (OTHER_DIGEST, {'platformLockDigest'}),
    'harness_sha': ('9' * 40, {'harnessSha'}),
    'release_tier': ('ga', {'releaseTier'}),
}
OTHER_INCIDENT = _receipt_for_row(12)
OTHER_INCIDENT['observations'][-1]['incident_id'] = 'incident-of-another-fault'
UNDATED = _receipt_for_row(2)
UNDATED['observations'][0].pop('fault_started_at')
ROW_CHANGES = {
    'slower recovery': (2, {'overrides': {2: _receipt_for_row(2, recovery=9)}}, {'recoveryMinutes'}),
    'a person was needed': (2, {'overrides': {2: _receipt_for_row(2, person_minutes=4)}}, {'personMinutes'}),
    'the gate failed': (2, {'fail_row': 2}, {
        'result', 'harnessError.type', 'harnessError.message', 'exitCode', 'status', 'error',
        'stderrTail', 'inboxVerified', 'notificationVerified', 'snsMessageIds'}),
    'an undated fault': (2, {'overrides': {2: UNDATED}}, {
        'status', 'error', 'inboxVerified', 'notificationVerified', 'snsMessageIds'}),
    'the notice of another incident': (12, {'overrides': {12: OTHER_INCIDENT}}, {
        'recoveryMinutes', 'status', 'error', 'inboxVerified', 'notificationVerified', 'snsMessageIds'}),
}


def qualify(tmp_path, aws=None, config=None, tap=None, **gate):
    tap = tap or FakeTap()
    runner, _ = _fake_gate_runner(tap=tap, **gate)
    deps = _deps(aws or FakeRunsItselfAws(), runner, tap)
    return driver.run_qualification(config or _config(tmp_path), deps)


def qualify_with_a_package(tmp_path, **gate):
    aws, package = FakeRunsItselfAws(), tmp_path / 'package'
    deployed = aws('cloudformation', 'get-template', '--stack-name', STACK)['TemplateBody']
    template_sha256 = candidate_lock.write_package(package, deployed)
    return qualify(tmp_path, aws, _config(tmp_path, qualification_package=package), **gate), template_sha256


@pytest.mark.parametrize(('change', 'expected'), STACK_CHANGES.values(), ids=STACK_CHANGES)
def test_the_proof_follows_the_stacks_it_was_measured_on(tmp_path, traceable_inbox, change, expected):  # noqa: F811
    before, aws = qualify(tmp_path), FakeRunsItselfAws()
    change(aws)
    assert before['status'] == 'PASS'
    assert moved_fields(before, qualify(tmp_path, aws)) == expected


@pytest.mark.parametrize(('name', 'value', 'expected'), [(name, *change) for name, change in CONFIG_CHANGES.items()])
def test_the_proof_follows_the_run_it_belongs_to(tmp_path, traceable_inbox, name, value, expected):  # noqa: F811
    config = dataclasses.replace(_config(tmp_path), **{name: value})
    assert moved_fields(qualify(tmp_path), qualify(tmp_path, config=config)) == expected


def test_the_proof_names_the_two_stacks_of_the_run(tmp_path, traceable_inbox):  # noqa: F811
    swapped = _config(tmp_path, stack_name=BUDGET_STACK, budget_stack_name=STACK)
    proof = qualify(tmp_path, config=swapped)
    assert (proof['stackName'], proof['budgetStackName']) == (BUDGET_STACK, STACK)


def test_the_proof_gives_the_time_it_was_made(tmp_path):
    tap = FakeTap()
    observed_at = dt.datetime.fromisoformat(qualify(tmp_path, tap=tap)['observedAt'])
    assert observed_at == tap.clock.current


def test_the_proof_names_the_packaged_template_the_stacks_were_created_from(tmp_path):
    proof, template_sha256 = qualify_with_a_package(tmp_path)
    assert proof['qualificationTemplateSha256'] == template_sha256


def test_each_row_names_the_stack_it_ran_on(tmp_path):
    rows = qualify(tmp_path)['rows']
    assert {row: rows[driver.ROW_TO_OPERATES_ID[row]]['stackName'] for row in driver.REQUIRED_ROWS} == {
        row: BUDGET_STACK if row == 3 else STACK for row in driver.REQUIRED_ROWS}


def test_each_row_ends_when_its_gate_returned(tmp_path):
    class TimedTap(FakeTap):
        def deliver(self, row, stack):
            super().deliver(row, stack)
            started[row] = self.clock.current

    started = {}
    rows = qualify(tmp_path, tap=TimedTap())['rows']
    for row in driver.REQUIRED_ROWS:
        ended_at = dt.datetime.fromisoformat(rows[driver.ROW_TO_OPERATES_ID[row]]['endedAt'])
        assert ended_at == started[row] + dt.timedelta(minutes=5)


@pytest.mark.parametrize(('row', 'gate', 'expected'), ROW_CHANGES.values(), ids=ROW_CHANGES)
def test_a_rows_entry_follows_what_its_gate_reported(tmp_path, traceable_inbox, row, gate, expected):  # noqa: F811
    before, after = qualify(tmp_path), qualify(tmp_path, **gate)
    entry = f'rows.{driver.ROW_TO_OPERATES_ID[row]}.'
    outside = {name for name in moved_fields(before, after) if not name.startswith(entry)}
    assert {name.removeprefix(entry) for name in moved_fields(before, after) - outside} == expected
    assert outside <= {'status', 'unattendedPersonMinutes'}
    assert ('status' in outside) == ('status' in expected)


def test_the_proof_adds_up_the_minutes_a_person_spent(tmp_path, traceable_inbox):  # noqa: F811
    receipts = {row: _receipt_for_row(row, person_minutes=minutes) for row, minutes in ((2, 4), (3, 1.5))}
    assert qualify(tmp_path, overrides=receipts)['unattendedPersonMinutes'] == 5.5


def test_a_rows_topic_evidence_names_its_own_notices(tmp_path):
    rows, owe_a_notice = qualify(tmp_path)['rows'], driver.ROW_ALARMS.keys() | driver.ROW_WATCHDOG_STAGES.keys()
    for row in driver.REQUIRED_ROWS:
        entry = rows[driver.ROW_TO_OPERATES_ID[row]]
        assert entry['snsMessageIds'] == [f'sns-{row}']
        assert entry['notificationVerified'] is (row in owe_a_notice)


def test_a_rows_inbox_evidence_names_the_incidents_of_its_own_notices(tmp_path):
    rows = qualify(tmp_path)['rows']
    for row in driver.ROW_WATCHDOG_STAGES:
        entry = rows[driver.ROW_TO_OPERATES_ID[row]]
        assert entry['inboxVerified'] is True and entry['inboxIncidentIds'] == [f'incident-{row}']


def test_a_row_whose_gate_could_not_start_names_its_stack_and_the_reason(tmp_path):
    def no_gate(_command):
        raise FileNotFoundError('no such gate')

    proof = driver.run_qualification(_config(tmp_path), _deps(FakeRunsItselfAws(), no_gate))
    assert proof['rows']['operates-3'] == {
        'status': 'FAIL', 'stackName': BUDGET_STACK, 'inboxVerified': False,
        'error': 'Gate harness did not run: no such gate'}


def test_no_proof_field_is_without_a_test_that_moves_it(tmp_path):
    with_a_package, _ = qualify_with_a_package(tmp_path)
    proof = fields({**qualify(tmp_path), **with_a_package, 'rows': None}).keys() - {'rows'}
    moved = set().union(*(expected for _, expected in (*STACK_CHANGES.values(), *CONFIG_CHANGES.values())))
    # Each of these has a test of its own above, except the image digest, which the round-trip test's verifier compares.
    compared = {'observedAt', 'stackName', 'budgetStackName', 'qualificationTemplateSha256', 'unattendedPersonMinutes',
                'imageDigest'}
    assert proof - moved - compared == set()


def test_no_row_field_is_without_a_test_that_moves_it(tmp_path):
    with_every_field = set().union(*(fields(entry) for entry in qualify(tmp_path, fail_row=2)['rows'].values()))
    moved = set().union(*(expected for *_, expected in ROW_CHANGES.values()))
    # Each of these has a test of its own above.
    assert with_every_field - moved == {'stackName', 'endedAt', 'inboxIncidentIds'}
