"""A live fault case counts only when what it observed bears out that the promise was kept."""
from __future__ import annotations

import copy
import datetime as dt
from typing import Callable

import pytest

import fault_proof
from fault_lab import FIRST_FAULT, RUN_STARTED_AT, built, moment, passing_proof, sampled
from fault_rule import rule_problems
import release_gates as gates
from release_promise_v2 import instant
from test_release_gates import FAULT_RULES, SUITE, DriverRun, gate, run  # noqa: F401
from test_release_promise_v2 import NOW

WORKER, ZONE, STORAGE, RESTORE, REPAIR = (
    'worker_killed_mid_job', 'zone_loss', 'storage_outage', 'restore_boots_product', 'failed_rollback_repaired')
STOPPED, KILLED = FAULT_RULES[WORKER]['losses']
WINDOW = instant(RUN_STARTED_AT), NOW
EVERY_FAULT_CASE = sorted(FAULT_RULES)


def at(seconds: float) -> str:
    return moment(FIRST_FAULT, seconds)


def judged(case: str, spoil: Callable[[dict, dict], object], window: tuple = WINDOW) -> str:
    """The problems of a passing proof after its first loss, or the proof itself, was spoiled."""
    rule, proof = built(FAULT_RULES[case]), passing_proof(FAULT_RULES[case])
    spoil(next(iter(proof['losses'].values())), proof)
    return '; '.join(fault_proof.proof_problems(rule, proof, window))


@pytest.mark.parametrize('case', EVERY_FAULT_CASE)
def test_observations_that_meet_the_rule_pass(case):
    assert judged(case, lambda loss, proof: None) == ''


def _paths(node: object, path: tuple = ()) -> list[tuple]:
    """Every field of the observations, down to the first of each list of samples."""
    if isinstance(node, dict):
        return [found for key, value in node.items() for found in ((*path, key), *_paths(value, (*path, key))) if path[-1:] != ('parameters',)]
    return _paths(node[0], (*path, 0)) if isinstance(node, list) and node and isinstance(node[0], dict) else []


@pytest.mark.parametrize('case', EVERY_FAULT_CASE)
def test_leaving_out_any_field_is_red(case):
    rule = built(FAULT_RULES[case])
    for *parents, field in _paths(passing_proof(rule)):
        proof = passing_proof(rule)
        holder = proof
        for key in parents:
            holder = holder[key]
        del holder[field]
        assert fault_proof.proof_problems(rule, proof, WINDOW), (*parents, field)


def _set(path: str, value: object) -> Callable[[dict, dict], None]:
    def spoil(loss: dict, _proof: dict) -> None:
        *parents, field = path.split('.')
        for key in parents:
            loss = loss[int(key)] if isinstance(loss, list) else loss[key]
        loss[int(field) if isinstance(loss, list) else field] = value
    return spoil


def _write(name: str, **changes) -> Callable[[dict, dict], None]:
    return lambda loss, _: next(write for write in loss['writes'] if write['id'] == name).update(changes)


def _lose(name: str) -> Callable[[dict, dict], None]:
    return lambda loss, _: loss['stored']['ids'].remove(name)


CLAIMS = {
    'a field that states a conclusion': (_set('lostWrites', 0), "unknown ['lostWrites']"),
    'an effect from another source': (_set('fault.effect.source', 'x'), 'must be read from'),
    'an effect without an ID': (_set('fault.effect.id', ''), 'has no ID'),
    'an effect seen before the fault': (_set('fault.effect.at', at(-1)), 'not seen while the fault lasted'),
    'a fault that ended before it began': (_set('fault.endedAt', at(-1)), 'not seen while the fault lasted'),
    'a fault before the run': (_set('fault.startedAt', '1999-01-01T00:00:00Z'), 'outside the run'),
    'a fault in the future': (_set('fault.endedAt', '2999-01-01T00:00:00Z'), 'outside the run'),
    'a fault without a time': (_set('fault.startedAt', 'today'), 'is not a time'),
    'no write attempted': (_set('writes', []), 'no write was attempted'),
    'one acknowledged write lost, one unanswered write stored': (_lose('during'), "acknowledged writes lost: ['during']"),
    'a write from nowhere': (lambda loss, _: loss['stored']['ids'].append('other'), 'other writes were stored than were sent'),
    'a write stored twice': (lambda loss, _: loss['stored']['ids'].append('before'), 'other writes were stored than were sent'),
    'two writes with one ID': (lambda loss, _: loss['writes'].append(dict(loss['writes'][0])), 'need different IDs'),
    'a write acknowledged before it was sent': (_write('during', sentAt=at(6)), 'acknowledged before it was sent'),
    'no write acknowledged before the fault': (_write('before', acknowledgedAt=None), 'no write was acknowledged before the fault'),
    'no write acknowledged at the end': (_write('after', acknowledgedAt=None), 'after everything was back'),
    'a late answer to an early write': (_write('after', sentAt=at(4)), 'after everything was back'),
    'writes read back too early': (_set('stored.at', at(300)), 'were read too early'),
    'an inbox read that began too late': (_set('inbox.from', at(1)), 'not read from before the fault until the end'),
    'an inbox read that ended too early': (_set('inbox.until', at(300)), 'not read from before the fault until the end'),
    'an inbox that hides a message': (_set('inbox.count', 7), 'counts other messages than it shows'),
    'an inbox nobody read': (_set('inbox', None), 'the read of the operator inbox must have exactly'),
    'help by hand': (_set('manualSteps', [{'step': 'restarted the service', 'at': at(5)}]), 'somebody acted by hand'),
    'silence about help': (_set('manualSteps', None), 'does not say what people did by hand'),
    'an unknown check': (_set('checks.all is well', {'at': at(3), 'of': 1, 'observed': 0}), "unknown ['all is well']"),
}


@pytest.mark.parametrize('case', EVERY_FAULT_CASE)
@pytest.mark.parametrize('claim', CLAIMS)
def test_an_observation_that_contradicts_another_is_red(case, claim):
    spoil, problem = CLAIMS[claim]
    assert problem in judged(case, spoil)


@pytest.mark.parametrize('case', EVERY_FAULT_CASE)
def test_a_write_during_the_fault_is_acknowledged_unless_the_fault_stops_writes(case):
    stops = 'writesStop' in FAULT_RULES[case]

    def refuse(loss: dict, proof: dict) -> None:
        _write('during', acknowledgedAt=None)(loss, proof)
    problem = judged(case, refuse)
    assert problem == '' if stops else 'no write was acknowledged during the fault' in problem

    def nobody_tried(loss: dict, _proof: dict) -> None:
        loss['writes'] = [write for write in loss['writes'] if write['id'] in ('before', 'after')]
        loss['stored']['ids'] = ['before', 'after']
    assert 'during the fault' in judged(case, nobody_tried)


@pytest.mark.parametrize('case', EVERY_FAULT_CASE)
def test_every_planned_effect_of_the_fault_must_be_seen(case):
    for name, loss in FAULT_RULES[case]['losses'].items():
        for field, expected in loss['effect'].items():
            for value in ('zone-a' if 'not' in expected else 'something else', None, -1):
                assert f'does not show that {name}' in judged(
                    case, lambda _, proof: proof['losses'][name]['fault']['effect']['seen'].update({field: value}))


def test_a_write_acknowledged_only_after_a_long_fault_was_not_acknowledged_during_it():
    assert 'no write was acknowledged during the fault' in judged(STORAGE, _write('during', acknowledgedAt=at(610)))


def test_an_exit_code_must_be_a_number_and_not_look_like_one():
    assert 'exitCode False does not show' in judged(WORKER, _set('fault.effect.seen.exitCode', False))


def test_a_graceful_stop_does_not_prove_a_kill():
    def stopped_twice(_loss: dict, proof: dict) -> None:
        proof['losses'][KILLED]['fault']['effect']['seen'] = dict(proof['losses'][STOPPED]['fault']['effect']['seen'])
    assert 'stopCode UserInitiated does not show that the worker is killed' in judged(WORKER, stopped_twice)


@pytest.mark.parametrize('case', sorted(name for name, rule in FAULT_RULES.items() if rule['recovery']['from'] == 'end'))
def test_a_fault_that_nobody_felt_is_red(case):
    length = FAULT_RULES[case]['minFaultSeconds']

    def failing(until: int) -> Callable[[dict, dict], None]:
        return lambda loss, _: loss.update(service=sampled(FIRST_FAULT, range(-20, length + 400, 10), range(10, until, 10)))
    assert judged(case, failing(length)) == '' and 'failed for only 0 s of the fault' in judged(case, failing(10))
    assert 'the fault was not there for as long as planned' in judged(case, failing(length - 10))


@pytest.mark.parametrize(('case', 'length'), [(STORAGE, 599), ('origin_unreachable', 299), (ZONE, 599)])
def test_a_fault_shorter_than_planned_is_red(case, length):
    assert f'the fault lasted {length} s, less than' in judged(case, _set('fault.endedAt', at(length)))


@pytest.mark.parametrize(('case', 'recovered', 'limit'), [(STORAGE, 720, 120), (ZONE, 180, 180)])
def test_recovery_is_computed_from_the_samples(case, recovered, limit):
    def back_after(seconds: int) -> Callable[[dict, dict], None]:
        def spoil(loss: dict, _proof: dict) -> None:
            loss['service'] = sampled(FIRST_FAULT, range(-20, 1200, 10), range(10, seconds, 10))
            loss['inbox']['until'] = loss['stored']['at'] = at(1200)
            _write('after', sentAt=at(800), acknowledgedAt=at(801))(loss, _proof)
            for seen in loss['checks'].values():
                seen.update({'at': at(800)} if 'at' in seen else {})
        return spoil
    assert judged(case, back_after(recovered)) == ''
    assert f'took {limit + 10} s, over the limit of {limit} s' in judged(case, back_after(recovered + 10))


SERVICE = {
    'it failed again at the end': (lambda loss, _: loss['service'][-1].update(failures=1), 'did not recover'),
    'one request failed later': (lambda loss, _: loss['service'][-9].update(failures=1), 'over the limit of 120 s'),
    'nobody watched it to the end': (lambda loss, _: loss['service'].pop(), 'were not watched for 300 s after everything was back'),
    'one sample is missing': (lambda loss, _: loss['service'].pop(5), 'were not sampled for 20 s'),
    'it was down before the fault': (lambda loss, _: loss['service'][0].update(failures=5), 'were not good before the fault'),
    'it was sampled only after the fault began': (lambda loss, _: loss.update(service=loss['service'][2:]), 'were not good before the fault'),
    'the samples are out of order': (lambda loss, _: loss['service'].reverse(), 'not in order'),
    'a sample was not counted': (lambda loss, _: loss['service'][3].update(failures=None), 'a sample was not counted'),
    'more failed than were sent': (lambda loss, _: loss['service'][3].update(failures=6), 'a sample was not counted'),
    'nothing was asked': (lambda loss, _: loss['service'][3].update(requests=0, failures=0), 'without a request shows nothing'),
    'no samples': (lambda loss, _: loss.update(service=[]), 'were not sampled'),
}


@pytest.mark.parametrize('name', SERVICE)
def test_a_service_that_was_not_watched_or_did_not_stay_up_is_red(name):
    spoil, problem = SERVICE[name]

    def exact_end(loss: dict, proof: dict) -> None:
        loss['service'] = [sample for sample in loss['service'] if sample['at'] <= at(940)]
        spoil(loss, proof)
    assert problem in judged(STORAGE, exact_end)


def test_reads_that_stop_too_long_during_a_zone_loss_are_red():
    def stop(first: int, until: int, end: int = 910) -> Callable[[dict, dict], None]:
        return lambda loss, _: loss.update(reads=sampled(FIRST_FAULT, range(-20, end, 10), range(first, until, 10)))
    assert judged(ZONE, stop(10, 60)) == '' and 'the longest stop of reads took 70 s, over the limit of 60 s' in judged(ZONE, stop(10, 70))
    assert 'the longest stop of reads took 560 s' in judged(ZONE, stop(50, 600))
    assert 'not good and watched until the end' in judged(ZONE, stop(890, 910)) and 'not good and watched until the end' in judged(ZONE, stop(10, 20, 900))
    assert 'reads were not good before the fault' in judged(ZONE, stop(-20, 0))


def test_a_zone_loss_that_was_watched_only_until_the_writes_were_back_is_red():
    def spoil(loss: dict, _proof: dict) -> None:
        loss['service'] = loss['service'][:14]
    assert 'writes were not watched for 300 s after everything was back' in judged(ZONE, spoil)


@pytest.mark.parametrize('case', sorted(name for name, rule in FAULT_RULES.items() if 'notice' in rule))
def test_a_person_must_be_told_the_right_cause_after_the_fault_began(case):
    assert 'was told nothing' in judged(case, lambda loss, _: loss['inbox'].update(count=0, messages=[]))
    assert "was told ['disk full']" in judged(case, _set('inbox.messages.0.cause', 'disk full'))
    assert 'was told nothing' in judged(case, _set('inbox.messages.0.at', at(-5)))
    assert 'outside the time that was read' in judged(case, _set('inbox.messages.0.at', at(-11)))


EVENTS = {
    'the tool returns another event': (_set('event.tool.id', 'event-9'), 'return different events'),
    'the tool returns none': (_set('event.tool', None), 'the event from the tool must have exactly'),
    'the event names another cause': (lambda loss, _: [found.update(what='task stopped') for found in loss['event'].values()], 'names "task stopped"'),
    'the event is about another job': (lambda loss, _: [found.update(jobId='job-9') for found in loss['event'].values()], 'does not say that this job finished'),
    'the event says the job did not finish': (lambda loss, _: [found.update(jobFinished=False) for found in loss['event'].values()], 'does not say that this job'),
    'the event is from 1999': (lambda loss, _: [found.update(at='1999-01-01T00:00:00Z') for found in loss['event'].values()], 'outside the run'),
    'the event is from 2999': (lambda loss, _: [found.update(at='2999-01-01T00:00:00Z') for found in loss['event'].values()], 'outside the run'),
    'the event is older than the fault': (lambda loss, _: [found.update(at=at(-1)) for found in loss['event'].values()], 'not from the time of the fault'),
    'the event is from long after': (lambda loss, _: [found.update(at=at(721)) for found in loss['event'].values()], 'not from the time of the fault'),
    'the event took no time': (lambda loss, _: [found.update(tookSeconds=0) for found in loss['event'].values()], 'the event says 0 s'),
    'the event took longer than the job': (lambda loss, _: [found.update(tookSeconds=421) for found in loss['event'].values()], 'but the job took 420 s'),
    'the job took too long': (_set('job.endedAt', at(421)), 'took 421 s, over the limit of 420 s'),
    'the job ended failed': (_set('job.status', 'failed'), 'the job must finish, but it ended failed'),
    'the job ended cancelled': (_set('job.status', 'cancelled'), 'the job must finish, but it ended cancelled'),
    'the job ran on another task': (_set('job.task', 'effect-9'), 'did not run on the task that was lost'),
    'the job began after the fault': (_set('job.startedAt', at(1)), 'was not running when the fault began'),
    'the job ended before the fault': (_set('job.endedAt', at(-1)), 'was not running when the fault began'),
    'the operator was told': (lambda loss, _: loss['inbox'].update(count=1, messages=[{'id': 'm', 'cause': 'worker lost', 'at': at(5)}]), 'healed itself'),
    'a partial layer is left': (_set('checks.partial layers left.observed', 1), 'partial layers left: 1'),
}


@pytest.mark.parametrize('name', EVENTS)
def test_a_lost_worker_needs_a_finished_job_and_one_event_for_everybody_who_asks(name):
    spoil, problem = EVENTS[name]
    assert problem in judged(WORKER, spoil) and STOPPED in judged(WORKER, spoil)


@pytest.mark.parametrize('name', ['', None])
def test_a_job_an_event_and_a_message_need_an_id(name):
    def nameless_job(loss: dict, _proof: dict) -> None:
        loss['job']['id'] = name
        for found in loss['event'].values():
            found['jobId'] = name
    assert 'the job has no ID' in judged(WORKER, nameless_job)
    assert 'the event has no ID' in judged(WORKER, lambda loss, _: [found.update(id=name) for found in loss['event'].values()])
    assert 'a message has no ID' in judged(ZONE, _set('inbox.messages.0.id', name))


@pytest.mark.parametrize('field', ['effect', 'job', 'event', 'time'])
def test_one_observation_cannot_answer_for_both_losses_of_a_worker(field):
    rule = built(FAULT_RULES[WORKER])
    proof = passing_proof(rule)
    first, second = proof['losses'][STOPPED], proof['losses'][KILLED]
    if field == 'time':
        original = copy.deepcopy(second)
        proof['losses'][KILLED] = copy.deepcopy(first) | {'fault': copy.deepcopy(first['fault']) | {'effect': original['fault']['effect'] | {'at': at(2)}}}
        proof['losses'][KILLED]['job'].update(id='job-9', task=original['fault']['effect']['id'])
        for found in proof['losses'][KILLED]['event'].values():
            found.update(id='event-9', jobId='job-9')
    elif field == 'effect':
        second['fault']['effect']['id'] = second['job']['task'] = first['fault']['effect']['id']
    elif field == 'job':
        second['job']['id'] = first['job']['id']
        for found in second['event'].values():
            found['jobId'] = first['job']['id']
    else:
        for found in second['event'].values():
            found['id'] = first['event']['route']['id']
    assert fault_proof.proof_problems(rule, proof, WINDOW) == [
        'one loss began before the watch over the other had ended' if field == 'time' else 'two losses share an effect, a job or an event']


def test_a_worker_that_was_only_stopped_proves_nothing_about_one_that_was_killed():
    assert f"missing ['{KILLED}']" in judged(WORKER, lambda loss, proof: proof['losses'].pop(KILLED))


INSTALLS = {
    'a Standard install': (lambda _, proof: proof['install'].update(databaseMultiAz=False, parameters={'Availability': 'Standard'}), 'has Availability Standard, not High'),
    'a Standard database called High': (lambda _, proof: proof['install'].update(databaseMultiAz=False), 'its database says otherwise'),
    'a variant only the suite names': (lambda _, proof: proof['install'].update(parameters={'StackVariant': 'high-availability'}), 'has Availability None, not High'),
    'a stack without an ID': (lambda _, proof: proof['install'].update(stackId='honua-gate-lab'), 'names no CloudFormation stack'),
    'an install made after the fault': (lambda _, proof: proof['install'].update(createdAt=at(1)), 'before the install existed'),
    'an install made in the future': (lambda _, proof: proof['install'].update(createdAt='2999-01-01T00:00:00Z'), 'outside the run'),
}


@pytest.mark.parametrize('name', INSTALLS)
def test_the_variant_is_read_from_the_install_and_not_from_the_suite(name):
    spoil, problem = INSTALLS[name]
    assert problem in judged(ZONE, spoil)


def test_an_install_from_before_the_run_counts_but_a_fault_from_before_it_does_not():
    assert judged(ZONE, lambda _, proof: proof['install'].update(createdAt='2026-12-01T00:00:00Z')) == ''
    began = FIRST_FAULT + dt.timedelta(seconds=1)
    assert 'outside the run' in judged(ZONE, lambda *_: None, (began, NOW))
    assert judged(ZONE, lambda *_: None, (None, NOW)) == 'nobody could read when this run started'


REPAIRS = {
    'nobody did it': (_set('manualSteps', []), 'was not done between the two states'),
    'it was never needed': (lambda loss, _: loss['repair']['before'].update(state=loss['repair']['after']['state']), 'the repair led from'),
    'it did not work': (_set('repair.after.state', 'failed'), 'the repair led from'),
    'it was done before the state was seen': (_set('manualSteps.0.at', at(5)), 'was not done between the two states'),
    'it was done after it had worked': (_set('manualSteps.0.at', at(31)), 'was not done between the two states'),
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
        _write('after', sentAt=at(950), acknowledgedAt=at(951))(loss, proof)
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
            assert f'{check["what"]}: looked at before everything was back' in judged(case, _set(f'checks.{check["what"]}.at', at(0)))


@pytest.mark.parametrize('observed', [['a', 'b'], ['', ''], ['a'], True])
def test_a_restore_must_bring_back_the_same_rows(observed):
    what = 'the checksum of the rows before and after'
    assert what in judged(RESTORE, lambda loss, _: loss['checks'][what].update(observed=observed))


def test_tasks_must_run_in_two_zones_again():
    assert 'zones with a running task: 1' in judged(ZONE, _set('checks.zones with a running task.observed', 1))


NEW_INSTALLS = {
    'it existed before the fault': (_set('newInstall.createdAt', at(-1)), 'not created by the repair'),
    'it was created after the repair': (_set('newInstall.createdAt', at(31)), 'not created by the repair'),
    'it has another variant': (_set('newInstall.parameters', {'Availability': 'High'}), 'has Availability High, not Standard'),
    'it was sampled late': (lambda loss, _: loss.update(service=loss['service'][1:]), 'not sampled from the end of the repair'),
    'it answered before the fault': (lambda loss, _: loss.update(service=sampled(FIRST_FAULT, range(-20, 400, 10))), 'not sampled from the end of the repair'),
    'it failed at the end': (lambda loss, _: loss['service'][-1].update(failures=1), 'did not recover'),
}


@pytest.mark.parametrize('name', NEW_INSTALLS)
def test_a_restored_install_is_a_new_one_that_the_repair_made(name):
    spoil, problem = NEW_INSTALLS[name]
    assert problem in judged(RESTORE, spoil)


def test_the_service_never_fails_while_a_rollback_is_stuck():
    assert 'requests to the site failed' in judged(REPAIR, lambda loss, _: loss['service'][4].update(failures=1))


@pytest.mark.parametrize('case', [RESTORE, REPAIR])
def test_the_watch_lasts_until_after_the_repair(case):
    def late(loss: dict, _proof: dict) -> None:
        loss['repair']['after']['at'] = at(890)
        if case == RESTORE:
            loss['service'] = sampled(FIRST_FAULT, range(895, 1100, 10))
    assert 'were not watched for 300 s after everything was back' in judged(case, late)


@pytest.mark.parametrize('proof', [None, [], 'passed', {}, {'install': None, 'losses': {}}])
def test_a_result_without_observations_is_red(proof):
    assert fault_proof.proof_problems(built(FAULT_RULES[ZONE]), proof, WINDOW)


@pytest.mark.parametrize(('path', 'value'), [('service', [None]), ('checks', {'a': 1}), ('inbox.messages', [5]), ('writes', 'all fine'), ('stored.ids', None), ('stored.ids', [[]]), ('fault', [1, 2])])
def test_an_observation_of_the_wrong_shape_is_red_and_not_a_crash(path, value):
    assert judged(STORAGE, _set(path, value))


def test_naming_the_cause_as_a_notice_makes_the_operator_notice_required():
    rule = built(FAULT_RULES[WORKER])
    rule['notice'] = rule.pop('event')
    proof = passing_proof(rule)
    assert rule_problems(rule) == [] == fault_proof.proof_problems(rule, proof, WINDOW)
    proof['losses'][STOPPED]['inbox'].update(count=0, messages=[])
    assert 'was told nothing' in fault_proof.proof_problems(rule, proof, WINDOW)[0]


def spoiled(run: DriverRun, case: str, **changes) -> dict:  # noqa: F811
    def spoil(document: dict) -> None:
        next(entry for entry in document['cases'] if entry['id'] == case).update(changes)
    run.edit(SUITE, 'case-results.json', spoil)
    return next(item for found in run.verdict()['gates'] for item in found['cases'] if item['id'] == case)


@pytest.mark.parametrize(('case', 'changes', 'problem'), [
    (ZONE, {'proof': None}, 'no observations'), (ZONE, {'tested': None}, 'does not name the serverDigest it tested'),
    (ZONE, {'tested': {'serverDigest': 'sha256:' + 'f' * 64}}, "not the candidate's server"),
    ('ecs_task_kill', {'proof': passing_proof(FAULT_RULES[ZONE])}, 'the plan has no fault rule')])
def test_the_verdict_is_red_for_a_fault_case_without_its_proof(run, case, changes, problem):  # noqa: F811
    result = spoiled(run, case, **changes)
    assert result['status'] == gates.RED and problem in result['reason']


def test_the_verdict_judges_a_proof_by_when_its_own_run_started(run):  # noqa: F811
    assert run.verdict()['verdict'] == gates.PROVEN
    run.run_started_at = None
    cases = {item['id']: item['status'] for found in run.verdict()['gates'] for item in found['cases']}
    assert {name for name, status in cases.items() if status == gates.RED} == set(FAULT_RULES)


def test_a_zone_loss_that_is_not_proven_blocks_the_release_and_says_whose_promise_it_is(run):  # noqa: F811
    next(case for found in run.plan['gates'] for case in found['cases'] if case['id'] == ZONE)['missing'] = 'no case cuts a zone'
    verdict = run.verdict()
    [case] = [case for case in gate(verdict, 'runs-itself')['cases'] if case['status'] != gates.PROVEN]
    assert case['reason'] == 'not implemented: no case cuts a zone' and verdict['verdict'] == gates.NOT_PROVEN
    assert 'required of the High variant and blocks the release' in gates.render_markdown(verdict)
