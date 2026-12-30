"""The end of a fault case: a repair that worked, a restored install, and checks taken when everything is back."""
from __future__ import annotations

from typing import Callable

import pytest

from fault_lab import FIRST_FAULT, sampled
from test_fault_proof import EVERY_FAULT_CASE, REPAIR, RESTORE, STORAGE, ZONE, at, change_write, judged, put
from test_release_gates import FAULT_RULES


REPAIRS = {
    'nobody did it': (put('manualSteps', []), 'was not done between the two states'),
    'it was never needed': (lambda loss, _: loss['repair']['before'].update(state=loss['repair']['after']['state']), 'the repair led from'),
    'it did not work': (put('repair.after.state', 'failed'), 'the repair led from'),
    'it was done before the state was seen': (put('manualSteps.0.at', at(5)), 'was not done between the two states'),
    'it was done after it had worked': (put('manualSteps.0.at', at(31)), 'was not done between the two states'),
    'somebody did more': (lambda loss, _: loss['manualSteps'].append({'step': 'edited the database', 'at': at(21)}), "by hand: ['edited the database']"),
}


@pytest.mark.parametrize('case', [RESTORE, REPAIR])
@pytest.mark.parametrize('name', REPAIRS)
def test_a_documented_repair_must_be_needed_done_and_seen_to_work(case, name):
    spoil, problem = REPAIRS[name]
    assert problem in judged(case, spoil)


def _repaired_after(seconds: int) -> Callable[[dict, dict], None]:
    def spoil(loss: dict, proof: dict) -> None:
        loss['repair']['after']['at'] = at(seconds)
        loss['service'] = sampled(FIRST_FAULT, range(seconds + 5, 1300, 10))
        loss['inbox']['until'] = loss['stored']['at'] = at(1300)
        change_write('after', sentAt=at(950), acknowledgedAt=at(951))(loss, proof)
        for seen in loss['checks'].values():
            seen['at'] = at(950)
    return spoil


def test_a_restore_has_a_limit_of_its_own():
    assert judged(RESTORE, _repaired_after(900)) == ''
    assert 'the repair took 901 s, over the limit of 900 s' in judged(RESTORE, _repaired_after(901))


DURING, AFTERWARDS = 'feature requests that failed', 'tasks that were replaced'
CHECKS = {
    'too little was looked at': (DURING, {'of': 59}, 'looked at 59, needed 60'),
    'nothing was looked at': (AFTERWARDS, {'of': 0}, 'looked at 0, needed 1'),
    'one failed': (DURING, {'observed': 1}, 'feature requests that failed: 1'),
    'it was not counted': (DURING, {'observed': None}, 'was not counted'),
    'it was a claim': (DURING, {'observed': True}, 'was not counted'),
    'more were counted than seen': (DURING, {'observed': 101}, 'was not counted'),
    'it was counted before the fault': (DURING, {'from': at(-1)}, 'not counted for the whole fault'),
    'it was counted after the fault': (DURING, {'until': at(601)}, 'not counted for the whole fault'),
    'it was counted for a moment': (DURING, {'until': at(579)}, 'not counted for the whole fault'),
    'it was seen before everything was back': (AFTERWARDS, {'at': at(639)}, 'looked at before everything was back'),
}


@pytest.mark.parametrize('name', CHECKS)
def test_a_check_counts_what_it_saw_and_out_of_how_many(name):
    what, changes, problem = CHECKS[name]
    assert problem in judged(STORAGE, lambda loss, _: loss['checks'][what].update(changes))


@pytest.mark.parametrize('case', EVERY_FAULT_CASE)
def test_the_end_state_is_not_looked_at_when_the_fault_begins(case):
    for check in FAULT_RULES[case]['checks']:
        if 'during' not in check:
            assert f'{check["what"]}: looked at before everything was back' in judged(case, put(f'checks.{check["what"]}.at', at(0)))


@pytest.mark.parametrize('observed', [['a', 'b'], ['', ''], ['a'], True])
def test_a_restore_must_bring_back_the_same_rows(observed):
    what = 'the checksum of the rows before and after'
    assert what in judged(RESTORE, lambda loss, _: loss['checks'][what].update(observed=observed))


def test_tasks_must_run_in_two_zones_again():
    assert 'zones with a running task: 1' in judged(ZONE, put('checks.zones with a running task.observed', 1))


NEW_INSTALLS = {
    'it existed before the fault': (put('newInstall.createdAt', at(-1)), 'not created by the repair'),
    'it was created after the repair': (put('newInstall.createdAt', at(31)), 'not created by the repair'),
    'it is the old one': (lambda loss, proof: loss['newInstall'].update(stackId=proof['install']['stackId']), 'the new install is the old one'),
    'it has another variant': (put('newInstall.parameters', {'Availability': 'High'}), 'has Availability High, not Standard'),
    'it was sampled late': (lambda loss, _: loss.update(service=loss['service'][1:]), 'not sampled from the end of the repair'),
    'it answered before the fault': (lambda loss, _: loss.update(service=sampled(FIRST_FAULT, range(-20, 400, 10))), 'not sampled from the end of the repair'),
    'it failed at the end': (lambda loss, _: loss['service'][-1].update(failures=1), 'did not recover'),
}


@pytest.mark.parametrize('name', NEW_INSTALLS)
def test_a_restored_install_is_a_new_one_that_the_repair_made(name):
    spoil, problem = NEW_INSTALLS[name]
    assert problem in judged(RESTORE, spoil)


def test_the_service_never_fails_while_a_rollback_is_stuck():
    assert 'requests to the site failed' in judged(REPAIR, lambda loss, _: loss['service'][40].update(failures=1))


@pytest.mark.parametrize('case', [RESTORE, REPAIR])
def test_the_watch_lasts_until_after_the_repair(case):
    def late(loss: dict, _proof: dict) -> None:
        loss['repair']['after']['at'] = at(890)
        if case == RESTORE:
            loss['service'] = sampled(FIRST_FAULT, range(895, 1100, 10))
    assert 'were not watched for 300 s after everything was back' in judged(case, late)
