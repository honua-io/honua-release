"""A fault rule that nobody could judge, or that is looser than what was promised, is refused."""
from __future__ import annotations

import copy

import pytest

from fault_rule import unready_problems
import live_suite_rules
from live_failure_suite import CASES
import release_gates as gates
from test_release_gates import FAULT_RULES, PLAN

STANDARD, HIGH = 'Standard', 'High'
PROMISED = {  # availability, shortest fault, recovery limit and what it counts from, longest stop of reads
    'worker_killed_mid_job': (STANDARD, 0, 420, 'start', None), 'storage_outage': (STANDARD, 600, 120, 'end', None),
    'storage_throttled': (STANDARD, 600, 60, 'end', None), 'database_connections_exhausted': (STANDARD, 600, 60, 'end', None),
    'zone_loss': (HIGH, 600, 180, 'start', 60), 'origin_unreachable': (STANDARD, 300, 180, 'end', None),
    'restore_boots_product': (STANDARD, 0, None, 'start', None), 'failed_rollback_repaired': (STANDARD, 0, None, 'start', None)}


def planned(plan: dict, case: str) -> dict:
    return next(found for item in plan['gates'] for found in item['cases'] if found['id'] == case)


def changed(case: str, change) -> list[str]:
    plan = copy.deepcopy(PLAN)
    change(planned(plan, case))
    return gates.plan_problems(plan)


def test_the_plan_demands_what_was_promised():
    assert {name: (rule['install']['Availability'], rule['minFaultSeconds'], rule['recovery'].get('maxSeconds'), rule['recovery']['from'],
                   rule.get('maxReadOutageSeconds')) for name, rule in FAULT_RULES.items()} == PROMISED
    assert FAULT_RULES['database_connections_exhausted']['install']['Size'] == 'Small'
    assert FAULT_RULES['restore_boots_product']['repair']['maxSeconds'] == 900


@pytest.mark.parametrize('case', sorted(live_suite_rules.NEEDS_FAULT_RULE))
def test_only_a_fault_that_stops_writes_excuses_a_write_that_was_not_acknowledged(case):
    def turn(found: dict) -> None:
        if found['fault'].pop('writesStop', None) is None:
            found['fault']['writesStop'] = True
    assert any('writesStop holds for' in text for text in changed(case, turn))


def test_the_two_losses_of_a_worker_leave_different_traces():
    stopped, killed = (loss['effect'] for loss in FAULT_RULES['worker_killed_mid_job']['losses'].values())
    assert (stopped['stopCode'], stopped['exitCode']) == (['UserInitiated'], [0, 137, 143])
    assert killed == {'experimentId': {'startsWith': 'EXP'}, 'stopCode': ['EssentialContainerExited'], 'container': ['honua'],
                      'exitCode': [137], 'containerReason': {'without': 'memory'}}


def test_a_cut_origin_is_told_from_a_crashed_server():
    [loss] = FAULT_RULES['origin_unreachable']['losses'].values()
    assert loss['effect'] == {'contentNetworkAnswer': [504], 'loadBalancerAnswer': [200]}


@pytest.mark.parametrize('case', sorted(FAULT_RULES))
def test_every_value_that_shows_a_fault_waits_for_the_first_live_run(case):
    rule = FAULT_RULES[case]
    values = {field for loss in rule['losses'].values() for part in ('before', 'effect') for field in loss.get(part, {})}
    assert set(rule['unconfirmed']) == values | ({'failureShare'} & set(rule['recovery']))
    found = changed(case, lambda planned_case: planned_case.pop('missing'))
    if case in CASES:
        assert all(any(f'the value "{name}" is unconfirmed until the first live run' in text for text in found) for name in rule['unconfirmed'])


def test_the_plan_names_how_much_must_fail_and_how_long_the_product_was_well_before():
    assert {name: rule['recovery']['failureShare'] for name, rule in FAULT_RULES.items() if 'failureShare' in rule['recovery']} == {
        'storage_outage': 1.0, 'origin_unreachable': 1.0, 'storage_throttled': 0.5, 'database_connections_exhausted': 0.5}
    assert {name for name, rule in FAULT_RULES.items() if rule.get('baselineSeconds') == 300} == set(FAULT_RULES) - {
        'worker_killed_mid_job', 'restore_boots_product'}


def test_every_fault_case_of_the_committed_plan_still_says_what_is_missing():
    assert set(FAULT_RULES) == live_suite_rules.NEEDS_FAULT_RULE and gates.plan_problems(PLAN) == []
    assert all(planned(PLAN, case)['missing'] for case in FAULT_RULES)


def test_a_repair_without_a_measured_limit_is_not_ready():
    rule = FAULT_RULES['failed_rollback_repaired'] | {'unconfirmed': []}
    assert 'without a limit for its recovery and its repair' in unready_problems(rule)[0]
    assert unready_problems(rule | {'repair': rule['repair'] | {'maxSeconds': 600}}) == []


@pytest.mark.parametrize('case', sorted(CASES))
def test_the_plan_repeats_every_part_of_the_rule_of_a_live_case(case):
    for name, value in live_suite_rules.suite_rule(case).items():
        other = [*value, 'x'] if isinstance(value, list) else not value if isinstance(value, bool) else f'{value} other'
        assert any(text.startswith(f'case {case}: the live suite judges it by') for text in changed(case, lambda found: found['suite'].update({name: other})))
    assert changed(case, lambda found: found.pop('suite'))


@pytest.mark.parametrize('limit', [300.0, 1800.0])
def test_a_limit_changed_only_in_the_live_suite_is_refused(monkeypatch, limit):
    spec = copy.deepcopy(CASES['worker_killed_mid_job'])
    object.__setattr__(spec.pass_rule, 'max_recovery_seconds', limit)
    monkeypatch.setitem(live_suite_rules.CASES, 'worker_killed_mid_job', spec)
    [problem] = gates.plan_problems(PLAN)
    assert problem.startswith('case worker_killed_mid_job: ') and str(limit) in problem


@pytest.mark.parametrize(('change', 'problem'), [
    (lambda case: case['fault']['recovery'].update(maxSeconds=9999), 'the fault rule allows 9999 s, the suite 420.0 s'),
    (lambda case: case['fault'].update(notice=case['fault'].pop('event')), 'disagree on whether the operator is told')])
def test_the_two_rules_of_one_case_must_agree(change, problem):
    assert changed('worker_killed_mid_job', change) == [f'case worker_killed_mid_job: {problem}'] or problem in changed('worker_killed_mid_job', change)[0]


def test_a_case_that_the_suite_runs_on_another_variant_is_refused(monkeypatch):
    monkeypatch.setattr(live_suite_rules, 'AVAILABILITY', {None: 'High'} | {variant: 'High' for variant in live_suite_rules.StackVariant})
    found = changed('worker_killed_mid_job', lambda case: case['suite'].update(availability='High'))
    assert 'case worker_killed_mid_job: the suite runs it with Availability High' in found


@pytest.mark.parametrize('case', sorted(live_suite_rules.NEEDS_FAULT_RULE))
def test_a_fault_case_cannot_lose_its_rule(case):
    assert f'case {case}: this case needs a fault rule' in changed(case, lambda found: (found.pop('fault'), found.pop('missing')))


@pytest.mark.parametrize(('change', 'problem'), [
    (lambda case: case.pop('missing'), 'the live suite has no such case, so something is still missing'),
    (lambda case: (case.pop('missing'), case['fault']['recovery'].pop('maxSeconds')), 'without a limit for its recovery and its repair'),
    (lambda case: (case.pop('missing'), case['fault'].update(provisional=['recovery'])), 'is an estimate until'),
    (lambda case: case.update(missing=''), 'missing must be a text'),
    (lambda case: case.update(limitation=''), 'limitation must be a text'),
    (lambda case: case.update(suite={}), 'the live suite has no such case'),
    (lambda case: case.update(producer='image-evidence'), 'only case results carry the proof'),
    (lambda case: case.update(producer='nobody'), 'unknown producer nobody'),
    (lambda case: case.update(fault=[]), 'a fault rule needs'),
    (lambda case: case['fault'].update(waived=True), 'a fault rule needs'),
    (lambda case: case['fault'].pop('notice'), 'must name one cause'),
    (lambda case: case['fault'].update(notice=''), 'must name one cause'),
    (lambda case: case['fault'].update(event='zone lost'), 'must name one cause'),
    (lambda case: case['fault'].update(event=case['fault'].pop('notice')), 'only a job that must finish'),
    (lambda case: case['fault'].update(install={}), 'install must name the parameters'),
    (lambda case: case['fault'].update(install={'Availability': 'high-availability'}), 'install must name the parameters'),
    (lambda case: case['fault'].update(losses={}), 'losses must name each fault'),
    (lambda case: case['fault'].update(losses=['a']), 'losses must name each fault'),
    (lambda case: case['fault'].update(losses={'a': {'source': '', 'effect': {'x': [1]}}}), 'needs the source and the effect'),
    (lambda case: case['fault'].update(losses={'a': {'source': 's', 'effect': {}}}), 'needs the source and the effect'),
    (lambda case: case['fault'].update(losses={'a': {'source': 's', 'effect': {'x': []}}}), 'needs the source and the effect'),
    (lambda case: case['fault'].update(losses={'a': {'source': 's', 'effect': {'x': {'same': 'y'}}}}), 'needs the source and the effect'),
    (lambda case: case['fault'].update(losses={name: {'source': 's', 'effect': {'x': [1]}} for name in 'ab'}), 'nobody could tell them apart'),
    (lambda case: case['fault'].update(unconfirmed=['nothing']), 'unconfirmed must list values that the rule has'),
    (lambda case: case['fault'].update(unconfirmed=[]), 'unconfirmed must list values that the rule has'),
    (lambda case: case['fault'].pop('baselineSeconds'), 'baselineSeconds must say'),
    (lambda case: case['fault'].update(baselineSeconds=0), 'baselineSeconds must say'),
    (lambda case: case['fault']['recovery'].update(failureShare=1.0), 'recovery.failureShare must say'),
    (lambda case: case['fault']['recovery'].update({'from': 'end'}), 'recovery.failureShare must say'),
    (lambda case: case['fault']['recovery'].update({'from': 'end', 'failureShare': 0}), 'recovery.failureShare must say'),
    (lambda case: case['fault']['recovery'].update({'from': 'end', 'failureShare': 1.1}), 'recovery.failureShare must say'),
    (lambda case: case['fault']['losses']['a zone is cut off'].pop('before'), 'needs the source and the effect'),
    (lambda case: case['fault']['losses']['a zone is cut off'].update(before={}), 'needs the source and the effect'),
    (lambda case: case['fault']['losses']['a zone is cut off']['effect'].update(cutZone={'startsWith': 1}), 'needs the source and the effect'),
    (lambda case: case['fault'].update(writesStop=False), 'writesStop can only be true'),
    (lambda case: case['fault']['recovery'].update(neverFails=False), 'can only be true'),
    (lambda case: case['fault']['recovery'].update(onNewInstall=True), 'only a repair leads to a new install'),
    (lambda case: case['fault'].update(provisional=[]), 'provisional must be a list'),
    (lambda case: case['fault'].update(minFaultSeconds=None), 'minFaultSeconds must be a number of seconds'),
    (lambda case: case['fault'].update(maxReadOutageSeconds=True), 'maxReadOutageSeconds must be a number of seconds'),
    (lambda case: case['fault']['recovery'].update(maxSeconds=float('inf')), 'recovery.maxSeconds must be a number'),
    (lambda case: case['fault']['recovery'].update({'from': 'later'}), 'recovery must say what recovers'),
    (lambda case: case['fault'].update(jobMustFinish=True), 'recovers as "the job"'),
    (lambda case: case['fault'].update(checks=None), 'checks must be a list'),
    (lambda case: case['fault'].update(checks=[{'what': 'x'}]), 'exactly one of'),
    (lambda case: case['fault'].update(checks=[{'what': 'x', 'max': 0, 'min': 0}]), 'exactly one of'),
    (lambda case: case['fault'].update(checks=[{'what': 'x', 'max': -1}]), 'cannot be compared'),
    (lambda case: case['fault'].update(checks=[{'what': 'x', 'same': False}]), 'cannot be compared'),
    (lambda case: case['fault'].update(repair={'step': 'x', 'before': 'a', 'after': 'a'}), 'different states'),
    (lambda case: case['fault'].update(repair={'step': 'x', 'before': 'a', 'after': 'b', 'maxSeconds': None}), 'repair.maxSeconds')])
def test_a_rule_that_cannot_be_judged_is_refused(change, problem):
    found = changed('zone_loss', change)
    assert any(text.startswith('case zone_loss: ') and problem in text for text in found)
