"""Only a fault that the failed attempt's own record proves in full allows its one retry."""
from __future__ import annotations

import pytest

from retry_rule import Attempt, outcome, refused_call_fault, unstarted_job_fault

FAULT = 'AWS refused DescribeAlarms with AccessDenied at 2026-12-29T10:00:00Z'
LOST = Attempt('run-1', 'no answer', FAULT)
PASSED = Attempt('run-2')
CALL = {'called': 'DescribeAlarms', 'code': 'AccessDenied', 'at': '2026-12-29T10:00:00Z',
        'refusal': 'AWS refused the alarms', 'error': 'An error occurred (AccessDenied)'}
NEVER_STARTED = {'name': 'verify', 'conclusion': 'failure', 'steps': []}


def test_attempts_that_all_passed_have_nothing_to_show():
    assert outcome([PASSED, PASSED]) == outcome([PASSED])
    assert outcome([PASSED]).problem is None and outcome([PASSED]).retry is None


def test_a_proven_fault_is_retried_once_and_shown():
    judged = outcome([LOST, PASSED])
    assert judged.problem is None
    assert judged.retry == {'failedRun': 'run-1', 'problem': 'no answer', 'fault': FAULT, 'retryRun': 'run-2'}


@pytest.mark.parametrize('attempts', [
    [Attempt('run-1', 'lost a write'), PASSED], [LOST], [LOST, LOST, PASSED], [PASSED, LOST],
    [LOST, Attempt('run-2', 'lost a write')], [Attempt('run-1', 'lost a write'), LOST, PASSED]],
    ids=['no proven fault', 'not retried', 'a retry of a retry', 'not retried after a pass', 'a retry that failed',
         'a product failure beside a fault'])
def test_every_other_failure_stays(attempts):
    judged = outcome(attempts)
    assert judged.problem and judged.retry is None


@pytest.mark.parametrize('problems', [['AWS refused the alarms'], ['AWS refused the alarms; An error occurred (AccessDenied)']])
def test_a_refused_call_that_explains_every_problem_is_a_fault(problems):
    assert refused_call_fault(problems, [CALL]) == FAULT


@pytest.mark.parametrize(('problems', 'calls'), [
    (['AWS refused the alarms', 'recovery took 700 s'], [CALL]), (['AWS refused the alarms after 700 s'], [CALL]),
    ([], [CALL]), ([''], [CALL]), ([None], [CALL]), (['AWS refused the alarms'], []), (['AWS refused the alarms'], None),
    ('AWS refused the alarms', [CALL]), (['AWS refused the alarms'], [CALL | {'code': ''}]),
    (['AWS refused the alarms'], [{'refusal': 'AWS refused the alarms'}]), (['AWS refused the alarms'], ['a person said so'])])
def test_a_problem_no_refused_call_explains_is_not_a_fault(problems, calls):
    assert refused_call_fault(problems, calls) is None


def test_a_job_that_never_started_is_a_fault():
    skipped = {'name': 'report', 'conclusion': 'skipped', 'steps': []}
    assert unstarted_job_fault([NEVER_STARTED, skipped]) == 'GitHub started no step of verify'


@pytest.mark.parametrize('jobs', [
    [], [{'name': 'verify', 'conclusion': 'success', 'steps': []}], [NEVER_STARTED | {'conclusion': 'cancelled'}],
    [NEVER_STARTED | {'steps': [{'name': 'Set up job'}]}], [{'name': 'verify', 'conclusion': 'failure'}],
    [NEVER_STARTED, {'name': 'report', 'conclusion': 'failure', 'steps': [{'name': 'judge'}]}]],
    ids=['no job', 'no failure', 'cancelled', 'a step ran', 'steps unknown', 'another job failed'])
def test_a_run_in_which_anything_ran_and_failed_is_not_a_fault(jobs):
    assert unstarted_job_fault(jobs) is None
