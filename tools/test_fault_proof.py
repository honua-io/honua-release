"""A live fault case counts only when its proof meets the rule in the gate plan."""
from __future__ import annotations

import copy

import pytest

import fault_proof
import release_gates as gates
from test_release_gates import FAULT_RULES, PLAN, SUITE, DriverRun, gate, passing_proof, run  # noqa: F401

STOPPED, KILLED = FAULT_RULES['worker_killed_mid_job']['jobsFinishAfter']
UNPROVEN_FAULTS = {
    'nothing confirms the fault': ({'faultConfirmed': False}, 'nothing confirms that the fault happened'),
    'recovery over its limit': ({'recoverySeconds': 10_000}, 'over the limit of'),
    'recovery not measured': ({'recoverySeconds': None}, 'recovery was not measured'),
    'one lost write': ({'lostWrites': 1}, 'acknowledged writes lost: 1'),
    'writes not counted': ({'lostWrites': None}, 'acknowledged writes lost: None'),
    'a notice of another cause': ({'notice': 'disk full'}, 'was told "disk full"'),
    'help by hand': ({'manualSteps': ['restarted the service']}, 'somebody acted by hand: restarted the service'),
    'silence about help': ({'manualSteps': None}, 'does not say what people did by hand'),
    'a failed check': ({'holds': {}}, 'not shown: '),
    'another setting': ({'setting': 'Medium'}, 'it ran on the Medium setting'),
    'a field nobody reads': ({'waived': True}, "unknown proof fields ['waived']"),
}


def judged(run: DriverRun, case: str, **changes) -> dict:  # noqa: F811
    """The case's result after its proof says something else."""
    def spoil(document: dict) -> None:
        next(entry for entry in document['cases'] if entry['id'] == case)['proof'].update(changes)
    run.edit(SUITE, 'case-results.json', spoil)
    return next(item for found in run.verdict()['gates'] for item in found['cases'] if item['id'] == case)


@pytest.mark.parametrize('case', sorted(FAULT_RULES))
@pytest.mark.parametrize('spoiled', UNPROVEN_FAULTS)
def test_a_fault_case_is_red_unless_its_proof_meets_the_rule(run, case, spoiled):  # noqa: F811
    changes, reason = UNPROVEN_FAULTS[spoiled]
    result = judged(run, case, **changes)
    assert result['status'] == gates.RED and reason in result['reason']


@pytest.mark.parametrize('case', sorted(name for name, rule in FAULT_RULES.items() if 'notice' in rule))
def test_a_fault_that_a_person_must_know_about_is_red_without_a_notice(run, case):  # noqa: F811
    assert 'was told "nothing"' in judged(run, case, notice=None)['reason']


HEALED = {'what': 'worker lost', 'at': '2026-12-10T01:00:00Z', 'jobFinished': True, 'tookSeconds': 420}


@pytest.mark.parametrize(('changes', 'reason'), [
    ({}, None), ({'what': 'task stopped'}, 'names "task stopped", not "worker lost"'), ({'at': 'yesterday'}, 'does not say when'),
    ({'jobFinished': False}, 'does not say that the job finished'), ({'tookSeconds': None}, 'was not measured'),
    ({'tookSeconds': 421}, 'took 421 s, over the limit of 420 s'), ({'note': 'fine'}, 'the recorded event must state')])
def test_a_worker_loss_that_healed_itself_needs_a_recorded_event_that_says_what_happened(run, changes, reason):  # noqa: F811
    result = judged(run, 'worker_killed_mid_job', events={STOPPED: HEALED, KILLED: HEALED | changes})
    assert result['status'] == (gates.RED if reason else gates.PROVEN)
    assert reason is None or f'after {KILLED}: ' in result['reason'] and reason in result['reason']


def test_every_worker_loss_needs_its_own_event_and_none_disturbs_the_operator(run):  # noqa: F811
    assert f'after {KILLED}: the recorded event' in judged(run, 'worker_killed_mid_job', events={STOPPED: HEALED})['reason']
    assert 'about a fault that healed itself' in judged(run, 'worker_killed_mid_job', notice='worker lost')['reason']


def test_naming_the_cause_as_a_notice_makes_the_operator_notice_required():
    rule = copy.deepcopy(FAULT_RULES['worker_killed_mid_job'])
    rule['notice'] = rule.pop('event')
    assert fault_proof.rule_problems(rule) == [] == fault_proof.proof_problems(rule, passing_proof(rule))
    assert 'was told "nothing"' in fault_proof.proof_problems(rule, passing_proof(rule) | {'notice': None})[0]


@pytest.mark.parametrize('ended', ['failed', 'cancelled', 'unknown', None])
@pytest.mark.parametrize('loss', [STOPPED, KILLED])
def test_a_job_that_did_not_finish_after_its_worker_died_is_red(run, loss, ended):  # noqa: F811
    result = judged(run, 'worker_killed_mid_job', jobs={STOPPED: 'completed', KILLED: 'completed'} | {loss: ended})
    assert result['status'] == gates.RED and f'the job must finish after {loss}, but it ended {ended}' in result['reason']


def test_a_worker_that_was_only_stopped_proves_nothing_about_one_that_was_killed(run):  # noqa: F811
    assert f'after {KILLED}, but it ended unknown' in judged(run, 'worker_killed_mid_job', jobs={STOPPED: 'completed'})['reason']


def test_zone_loss_counts_only_on_the_high_setting(run):  # noqa: F811
    assert judged(run, 'zone_loss')['status'] == gates.PROVEN
    result = judged(run, 'zone_loss', setting='default')
    assert result['status'] == gates.RED and 'it ran on the default setting, not on High' in result['reason']


def test_reads_that_stop_too_long_during_a_zone_loss_are_red(run):  # noqa: F811
    assert 'the longest stop of reads took 61 s, over the limit of 60 s' in judged(run, 'zone_loss', readOutageSeconds=61)['reason']


def test_every_verdict_says_that_the_default_install_uses_one_zone(run):  # noqa: F811
    assert run.verdict()['verdict'] == gates.PROVEN
    assert 'The default install uses one zone' in gates.render_markdown(run.verdict())


def test_only_the_documented_steps_may_be_done_by_hand(run):  # noqa: F811
    documented = FAULT_RULES['failed_rollback_repaired']['documentedSteps']
    assert judged(run, 'failed_rollback_repaired', manualSteps=documented)['status'] == gates.PROVEN
    assert judged(run, 'failed_rollback_repaired', manualSteps=[*documented, 'edited the database'])['status'] == gates.RED


def test_a_pass_without_a_proof_is_red(run):  # noqa: F811
    run.edit(SUITE, 'case-results.json', lambda document: [entry.pop('proof', None) for entry in document['cases']])
    cases = {item['id']: item['status'] for found in run.verdict()['gates'] for item in found['cases']}
    assert {name for name, status in cases.items() if status == gates.RED} == set(FAULT_RULES)


def test_a_case_with_a_missing_part_is_not_proven_although_its_producer_is_built(run):  # noqa: F811
    next(case for case in run.plan['gates'][2]['cases'] if case['id'] == 'zone_loss')['missing'] = 'no case cuts a zone'
    found = gate(run.verdict(), 'runs-itself')
    [case] = [case for case in found['cases'] if case['status'] != gates.PROVEN]
    assert case['reason'] == 'not implemented: no case cuts a zone' and found['status'] == gates.NOT_PROVEN


def test_every_fault_case_of_the_committed_plan_still_says_what_is_missing():
    cases = [case for found in PLAN['gates'] for case in found['cases'] if 'fault' in case]
    assert len(cases) == 8 and all(case['missing'] for case in cases) and gates.plan_problems(PLAN) == []


@pytest.mark.parametrize(('change', 'problem'), [
    (lambda case: case.pop('missing'), None),
    (lambda case: (case.pop('missing'), case['fault'].pop('maxRecoverySeconds')), 'without a recovery limit'),
    (lambda case: case.update(missing=''), 'missing must be a text'),
    (lambda case: case.update(limitation=''), 'limitation must be a text'),
    (lambda case: case.update(producer='image-evidence'), 'only case results carry the proof'),
    (lambda case: case.update(producer='nobody'), 'unknown producer nobody'),
    (lambda case: case.update(fault=[]), 'a fault rule needs'),
    (lambda case: case['fault'].pop('notice'), 'must name one cause'),
    (lambda case: case['fault'].update(waived=True), 'a fault rule needs'),
    (lambda case: case['fault'].update(setting='Standard'), 'the setting must be one of'),
    (lambda case: case['fault'].update(notice=''), 'must name one cause'),
    (lambda case: case['fault'].update(event='zone lost'), 'must name one cause'),
    (lambda case: case['fault'].update(event=case['fault'].pop('notice')), 'only a job that must finish'),
    (lambda case: case['fault'].update(holds=[]), 'holds must be a list of names'),
    (lambda case: case['fault'].update(jobsFinishAfter='a kill'), 'jobsFinishAfter must be a list of names'),
    (lambda case: case['fault'].update(maxRecoverySeconds=float('inf')), 'maxRecoverySeconds must be a number of seconds'),
    (lambda case: case['fault'].update(maxReadOutageSeconds=True), 'maxReadOutageSeconds must be a number of seconds')])
def test_a_rule_that_cannot_be_judged_is_refused(change, problem):
    plan = copy.deepcopy(PLAN)
    change(next(case for case in plan['gates'][2]['cases'] if case['id'] == 'zone_loss'))
    found = gates.plan_problems(plan)
    assert found == [] if problem is None else any(text.startswith('case zone_loss: ') and problem in text for text in found)


def test_a_proof_that_exactly_meets_its_limits_passes():
    assert all(fault_proof.proof_problems(rule, passing_proof(rule)) == [] for rule in FAULT_RULES.values())
