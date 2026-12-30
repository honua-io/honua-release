"""A live fault case counts only when what it observed bears out that the promise was kept."""
from __future__ import annotations

import copy
import datetime as dt
from typing import Callable

import pytest

import fault_proof
from fault_lab import FIRST_FAULT, RUN_STARTED_AT, built, moment, passing_proof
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
    spoil(proof['losses'][rule['losses'][0]], proof)
    return '; '.join(fault_proof.proof_problems(rule, proof, window))


@pytest.mark.parametrize('case', EVERY_FAULT_CASE)
def test_observations_that_meet_the_rule_pass(case):
    assert judged(case, lambda loss, proof: None) == ''


def _paths(node: object, path: tuple = ()) -> list[tuple]:
    """Every field of the observations, down to the first of each list of samples."""
    if isinstance(node, dict):
        return [found for key, value in node.items() for found in ((*path, key), *_paths(value, (*path, key))) if key != 'parameters']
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


CLAIMS = {
    'a field that states a conclusion': (_set('lostWrites', 0), "unknown ['lostWrites']"),
    'a fault nobody confirmed': (_set('fault.confirmedBy', ''), 'nothing confirms that the fault happened'),
    'a fault confirmed before it began': (_set('fault.confirmedAt', at(-1)), 'not confirmed while it lasted'),
    'a fault that ended before it began': (_set('fault.endedAt', at(-1)), 'not confirmed while it lasted'),
    'a fault before the run': (_set('fault.startedAt', '1999-01-01T00:00:00Z'), 'outside the run'),
    'a fault in the future': (_set('fault.endedAt', '2999-01-01T00:00:00Z'), 'outside the run'),
    'a fault without a time': (_set('fault.startedAt', 'today'), 'is not a time'),
    'no write attempted': (_set('writes', {'attempted': 0, 'acknowledged': 0, 'found': 0}), 'the writes must have exactly'),
    'no write acknowledged': (_set('writes.acknowledged', 0), '0 of 12 writes acknowledged proves nothing'),
    'more writes acknowledged than attempted': (_set('writes.acknowledged', 13), 'proves nothing'),
    'one acknowledged write lost': (_set('writes.found', 9), 'acknowledged writes lost: 1'),
    'more writes found than attempted': (_set('writes.found', 13), '13 writes found, but only 12 attempted'),
    'writes not counted': (_set('writes.found', None), 'the writes were not counted'),
    'no write before the fault': (_set('writes.firstAt', at(1)), 'do not span the fault'),
    'no write after the fault': (_set('writes.lastAt', at(-5)), 'do not span the fault'),
    'writes read back too early': (_set('writes.readBackAt', at(1)), 'not read back after the last one'),
    'an inbox read that began too late': (_set('inbox.from', at(1)), 'not read from before the fault until recovery'),
    'an inbox read that ended too early': (_set('inbox.until', at(16)), 'not read from before the fault until recovery'),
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


def test_no_write_attempted_is_red():
    def spoil(loss: dict, _proof: dict) -> None:
        loss['writes'].update(attempted=0, acknowledged=0, found=0)
    assert '0 of 0 writes acknowledged proves nothing' in judged(STORAGE, spoil)


def test_writes_that_were_read_back_before_recovery_are_red():
    def spoil(loss: dict, _proof: dict) -> None:
        loss['writes'].update(lastAt=at(5), readBackAt=at(20))
    assert 'read back before recovery' in judged(STORAGE, spoil)


@pytest.mark.parametrize(('case', 'length'), [(STORAGE, 599), ('origin_unreachable', 299), (ZONE, 1)])
def test_a_fault_shorter_than_planned_is_red(case, length):
    assert f'the fault lasted {length} s, less than' in judged(case, _set('fault.endedAt', at(length)) if length > 2 else lambda loss, _: loss['fault'].update(
        confirmedAt=at(1), endedAt=at(1)))


def _good_from(seconds: float) -> Callable[[dict, dict], None]:
    def spoil(loss: dict, _proof: dict) -> None:
        loss['service'] = [{'at': at(moment_), 'ok': moment_ < 10 or moment_ >= seconds} for moment_ in range(-20, 1200, 10)]
        loss['writes'].update(lastAt=at(1190), readBackAt=at(1200))
        loss['inbox'].update({'until': at(1200)})
    return spoil


@pytest.mark.parametrize(('case', 'recovered', 'limit'), [(STORAGE, 720, 120), (ZONE, 180, 180)])
def test_recovery_is_computed_from_the_samples(case, recovered, limit):
    def without_reads(loss: dict, proof: dict) -> None:
        _good_from(recovered)(loss, proof)
        if 'reads' in loss:
            loss['reads'] = [{'at': at(seconds), 'ok': True} for seconds in range(-20, 1200, 10)]

    def later(loss: dict, proof: dict) -> None:
        without_reads(loss, proof)
        loss['service'] = [sample | {'ok': sample['ok'] and sample['at'] != at(recovered)} for sample in loss['service']]
    assert judged(case, without_reads) == '' and f'took {limit + 10} s, over the limit of {limit} s' in judged(case, later)


SERVICE = {
    'it failed again at the end': (lambda loss, _: loss['service'][-1].update(ok=False), 'did not recover'),
    'nobody watched it afterwards': (lambda loss, _: loss.update(service=[s for s in loss['service'] if s['at'] <= at(680)]), 'were not watched for 60 s'),
    'nobody looked for a minute': (lambda loss, _: loss.update(service=loss['service'][:5] + loss['service'][11:]), 'were not sampled for'),
    'it was down before the fault': (lambda loss, _: loss['service'][0].update(ok=False), 'were not good before the fault'),
    'it was sampled only after the fault began': (lambda loss, _: loss.update(service=loss['service'][2:]), 'were not good before the fault'),
    'the samples are out of order': (lambda loss, _: loss['service'].reverse(), 'not in order'),
    'a sample says nothing': (lambda loss, _: loss['service'][3].update(ok=None), 'does not say whether it was good'),
    'no samples': (lambda loss, _: loss.update(service=[]), 'were not sampled'),
}


@pytest.mark.parametrize('name', SERVICE)
def test_a_service_that_was_not_watched_or_did_not_stay_up_is_red(name):
    spoil, problem = SERVICE[name]
    assert problem in judged(STORAGE, spoil)


def test_reads_that_stop_too_long_during_a_zone_loss_are_red():
    def stop(until: int) -> Callable[[dict, dict], None]:
        return lambda loss, _: loss.update(reads=[{'at': s['at'], 'ok': not at(0) < s['at'] < at(until)} for s in loss['reads']])
    assert judged(ZONE, stop(60)) == '' and 'the longest stop of reads took 70 s, over the limit of 60 s' in judged(ZONE, stop(70))
    assert 'the longest stop of reads' in judged(ZONE, lambda loss, _: loss.update(reads=[loss['reads'][0], *loss['reads'][10:]]))
    assert 'not sampled until recovery' in judged(ZONE, lambda loss, _: loss.update(reads=loss['reads'][:3]))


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
    'the event is older than the fault': (lambda loss, _: [found.update(at=at(-1)) for found in loss['event'].values()], 'older than the fault'),
    'the event took no time': (lambda loss, _: [found.update(tookSeconds=0) for found in loss['event'].values()], 'the event says 0 s'),
    'the event took longer than the job': (lambda loss, _: [found.update(tookSeconds=421) for found in loss['event'].values()], 'but the job took 420 s'),
    'the job took too long': (_set('job.endedAt', at(421)), 'took 421 s, over the limit of 420 s'),
    'the job ended failed': (_set('job.status', 'failed'), 'the job must finish, but it ended failed'),
    'the job ended cancelled': (_set('job.status', 'cancelled'), 'the job must finish, but it ended cancelled'),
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


@pytest.mark.parametrize('field', ['fault', 'job', 'event'])
def test_one_observation_cannot_answer_for_both_losses_of_a_worker(field):
    rule = built(FAULT_RULES[WORKER])
    proof = passing_proof(rule)
    first, second = proof['losses'][STOPPED], proof['losses'][KILLED]
    if field == 'fault':
        proof['losses'][KILLED] = copy.deepcopy(first)
        proof['losses'][KILLED]['job']['id'] = 'job-9'
        for found in proof['losses'][KILLED]['event'].values():
            found.update(id='event-9', jobId='job-9')
    elif field == 'job':
        second['job']['id'] = first['job']['id']
        for found in second['event'].values():
            found['jobId'] = first['job']['id']
    else:
        for found in second['event'].values():
            found['id'] = first['event']['route']['id']
    assert fault_proof.proof_problems(rule, proof, WINDOW) == ['two losses share a fault, a job or an event']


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


def test_a_restore_has_a_limit_of_its_own():
    assert judged(RESTORE, _set('repair.after.at', at(900))) == ''
    assert 'the repair took 901 s, over the limit of 900 s' in judged(RESTORE, _set('repair.after.at', at(901)))


CHECKS = {
    'nothing was looked at': ('feature requests that failed', {'of': 0}, 'nothing was looked at'),
    'one failed': ('feature requests that failed', {'observed': 1}, 'feature requests that failed: 1'),
    'it was not counted': ('feature requests that failed', {'observed': None}, 'was not counted'),
    'it was a claim': ('feature requests that failed', {'observed': True}, 'was not counted'),
    'more were counted than seen': ('feature requests that failed', {'observed': 101}, 'was not counted'),
    'it was seen after the fault': ('feature requests that failed', {'at': at(601)}, 'looked at the wrong time'),
    'it was seen before the fault': ('tasks that were replaced', {'at': at(-1)}, 'looked at the wrong time'),
}


@pytest.mark.parametrize('name', CHECKS)
def test_a_check_counts_what_it_saw_and_out_of_how_many(name):
    what, changes, problem = CHECKS[name]
    assert problem in judged(STORAGE, lambda loss, _: loss['checks'][what].update(changes))


@pytest.mark.parametrize('observed', [['a', 'b'], ['', ''], ['a'], True])
def test_the_zone_that_was_cut_must_be_the_zone_of_the_primary_database(observed):
    what = 'the zone that was cut and the zone of the primary database'
    assert what in judged(ZONE, lambda loss, _: loss['checks'][what].update(observed=observed))


def test_tasks_must_run_in_two_zones_again():
    assert 'zones with a running task: 1' in judged(ZONE, _set('checks.zones with a running task.observed', 1))


@pytest.mark.parametrize('proof', [None, [], 'passed', {}, {'install': None, 'losses': {}}])
def test_a_result_without_observations_is_red(proof):
    assert fault_proof.proof_problems(built(FAULT_RULES[ZONE]), proof, WINDOW)


@pytest.mark.parametrize(('path', 'value'), [('service', [None]), ('checks', {'a': 1}), ('inbox.messages', [5]), ('writes', 'all fine'), ('fault', [1, 2])])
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
