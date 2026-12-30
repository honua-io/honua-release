"""The planned fault itself: its effect was seen, it lasted, and the product was well before it."""
from __future__ import annotations

from typing import Callable

import pytest

from fault_lab import FIRST_FAULT, sampled
from test_fault_proof import EVERY_FAULT_CASE, KILLED, STOPPED, STORAGE, WORKER, ZONE, at, change_write, judged, put
from test_release_gates import FAULT_RULES


WRONG = {'same': 'zone-c', 'not': 'zone-a', 'min': 0, 'atLeast': 0, 'without': 'Killed: out of MEMORY', 'startsWith': 'x'}


def _wrong(expected: object) -> list:
    return [None, -1, *('something else' for _ in expected if isinstance(expected, list)), *(WRONG[name] for name in expected if name in WRONG)]


@pytest.mark.parametrize('case', EVERY_FAULT_CASE)
def test_every_planned_effect_of_the_fault_must_be_seen(case):
    for name, loss in FAULT_RULES[case]['losses'].items():
        for part in ('before', 'effect'):
            for field, expected in loss.get(part, {}).items():
                for value in _wrong(expected):
                    found = judged(case, lambda _, proof: proof['losses'][name]['fault'][part]['seen'].update({field: value}))
                    assert f'does not show that {name}' in found, (field, value)


def test_open_connections_below_the_limit_do_not_show_that_it_was_reached():
    def counted(connections: int) -> str:
        return judged('database_connections_exhausted', lambda loss, _: loss['fault']['effect']['seen'].update(
            openConnections=connections, connectionsAllowed=80))
    assert counted(80) == '' and 'openConnections 79 does not show' in counted(79)


def test_a_write_acknowledged_only_after_a_long_fault_was_not_acknowledged_during_it():
    assert 'no write was acknowledged during the fault' in judged(STORAGE, change_write('during', acknowledgedAt=at(610)))


def test_an_exit_code_must_be_a_number_and_not_look_like_one():
    assert 'exitCode False does not show' in judged(WORKER, put('fault.effect.seen.exitCode', False))


def test_a_graceful_stop_does_not_prove_a_kill():
    def stopped_twice(_loss: dict, proof: dict) -> None:
        proof['losses'][KILLED]['fault']['effect']['seen'].update(proof['losses'][STOPPED]['fault']['effect']['seen'], exitCode=137)
    assert 'stopCode UserInitiated does not show that the worker is killed' in judged(WORKER, stopped_twice)


FELT_UNTIL_THE_END = sorted(name for name, rule in FAULT_RULES.items() if rule['recovery']['from'] == 'end')


def _counted(length: int, failures: Callable[[int], int]) -> Callable[[dict, dict], None]:
    return lambda loss, _: loss.update(service=[
        {'at': at(when), 'requests': 1000, 'failures': failures(when)} for when in range(-310, length + 400, 10)])


@pytest.mark.parametrize('case', FELT_UNTIL_THE_END)
def test_every_sample_inside_the_fault_must_fail_at_the_planned_share(case):
    length, share = FAULT_RULES[case]['minFaultSeconds'], FAULT_RULES[case]['recovery']['failureShare']
    samples, enough = length // 10, round(1000 * share)

    def failing(when: int) -> int:
        return enough if 0 < when <= length else 0
    assert judged(case, _counted(length, failing)) == ''
    for name, failures, working in [
            ('none', lambda when: 0, samples),
            ('only the edges', lambda when: failing(when) if when in (10, length) else 0, samples - 2),
            ('one in a thousand', lambda when: min(1, failing(when)), samples),
            ('one good sample', lambda when: 0 if when == 200 else failing(when), 1),
            ('one failure too few', lambda when: enough - 1 if when == 200 else failing(when), 1)]:
        assert f'did not fail for the whole fault: in {working} of {samples} samples' in judged(case, _counted(length, failures)), name


def test_a_sample_that_only_touches_the_fault_does_not_have_to_fail():
    def shifted(loss: dict, _proof: dict) -> None:
        loss['service'] = sampled(FIRST_FAULT, range(-315, 1000, 10), range(15, 600, 10))
    assert judged(STORAGE, shifted) == ''


SAMPLED_BEFORE = sorted(name for name, rule in FAULT_RULES.items() if 'baselineSeconds' in rule)


@pytest.mark.parametrize('case', SAMPLED_BEFORE)
@pytest.mark.parametrize('when', [-310, -150, 0])
def test_a_product_that_was_already_failing_is_red(case, when):
    index = (when + 310) // 10
    assert 'were already failing before the fault' in judged(case, lambda loss, _: loss['service'][index].update(failures=1))


@pytest.mark.parametrize('case', SAMPLED_BEFORE)
def test_the_service_is_watched_long_enough_before_the_fault(case):
    assert judged(case, lambda loss, _: loss['service'].pop(0)) == ''
    assert 'were not watched for 300 s before the fault' in judged(case, lambda loss, _: loss.update(service=loss['service'][2:]))


@pytest.mark.parametrize(('when', 'red'), [(-300, False), (-301, True), (0, True), (5, True)])
def test_the_zone_of_the_database_is_read_shortly_before_it_is_cut(when, red):
    assert ('not read shortly before it' in judged(ZONE, put('fault.before.at', at(when)))) is red


@pytest.mark.parametrize(('case', 'length'), [(STORAGE, 599), ('origin_unreachable', 299), (ZONE, 599)])
def test_a_fault_shorter_than_planned_is_red(case, length):
    assert f'the fault lasted {length} s, less than' in judged(case, put('fault.endedAt', at(length)))
