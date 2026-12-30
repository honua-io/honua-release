"""Whether the observations of a live fault case meet the rule in the gate plan.

The live suite reports what it saw and when. Every conclusion is computed here: how long the fault lasted, when the service
was back, how many writes were lost, who was told. What a suite concludes by itself has no field, so it cannot count."""
from __future__ import annotations

import datetime as dt
import re
from typing import Callable

from release_promise_v2 import instant

STACK_ID = re.compile(r'arn:aws[a-z-]*:cloudformation:[a-z0-9-]+:[0-9]{12}:stack/[A-Za-z][A-Za-z0-9-]*/[0-9a-f-]{36}')
LONGEST_SAMPLE_GAP = 30
SHORTEST_STEADY_TIME = 60
EVENT_FIELDS = frozenset({'id', 'what', 'at', 'jobId', 'jobFinished', 'tookSeconds'})
Moments = Callable[[object], dt.datetime]


class NotShownError(ValueError):
    """An observation is missing, malformed, or contradicts another one."""


def _require(condition: object, problem: str) -> None:
    if not condition:
        raise NotShownError(problem)


def _fields(value: object, names: set | frozenset, what: str) -> dict:
    found = set(value) if isinstance(value, dict) else set()
    _require(isinstance(value, dict) and found == set(names),
             f'{what} must have exactly {sorted(names)}; missing {sorted(set(names) - found)}, unknown {sorted(map(str, found - set(names)))}')
    return value


def _seconds(start: dt.datetime, end: dt.datetime) -> float:
    return (end - start).total_seconds()


def _require_limit(what: str, seconds: float, limit: float) -> None:
    _require(seconds <= limit, f'{what} took {seconds:g} s, over the limit of {limit:g} s')


def _moments(earliest: dt.datetime, latest: dt.datetime) -> Moments:
    def read(text: object) -> dt.datetime:
        moment = instant(text)
        _require(moment is not None, f'{text!r} is not a time')
        _require(earliest <= moment <= latest, f'{text} is outside the run, or before the install existed')
        return moment
    return read


def _installed(rule: dict, install: object, window: tuple[dt.datetime | None, dt.datetime]) -> Moments:
    """The install as CloudFormation and the database describe it, whatever variant the suite was asked to test."""
    _fields(install, {'stackId', 'createdAt', 'parameters', 'databaseMultiAz'}, 'the install')
    _require(STACK_ID.fullmatch(str(install['stackId'])), 'the install names no CloudFormation stack')
    started, ended = window
    _require(started, 'nobody could read when this run started')
    created = _moments(dt.datetime.min.replace(tzinfo=dt.timezone.utc), ended)(install['createdAt'])
    parameters = install['parameters'] if isinstance(install['parameters'], dict) else {}
    for name, value in rule['install'].items():
        _require(parameters.get(name) == value, f'the install has {name} {parameters.get(name)}, not {value}')
    _require(install['databaseMultiAz'] is (parameters.get('Availability') == 'High'),
             f'the install says Availability {parameters.get("Availability")}, but its database says otherwise')
    return _moments(max(created, started), ended)


def _fault(rule: dict, fault: object, at: Moments) -> tuple[dt.datetime, dt.datetime]:
    _fields(fault, {'startedAt', 'endedAt', 'confirmedBy', 'confirmedAt'}, 'the fault')
    start, confirmed, end = (at(fault[name]) for name in ('startedAt', 'confirmedAt', 'endedAt'))
    _require(isinstance(fault['confirmedBy'], str) and fault['confirmedBy'], 'nothing confirms that the fault happened')
    _require(start <= confirmed <= end, 'the fault was not confirmed while it lasted')
    _require(_seconds(start, end) >= rule['minFaultSeconds'],
             f'the fault lasted {_seconds(start, end):g} s, less than the {rule["minFaultSeconds"]} s that the plan demands')
    return start, end


def _samples(samples: object, start: dt.datetime, at: Moments, what: str) -> list[tuple[dt.datetime, bool]]:
    _require(isinstance(samples, list) and samples, f'{what} were not sampled')
    found = [(at(_fields(sample, {'at', 'ok'}, 'a sample')['at']), sample['ok']) for sample in samples]
    _require(all(type(ok) is bool for _, ok in found), f'{what}: a sample does not say whether it was good')
    _require(all(before < after for (before, _), (after, _) in zip(found, found[1:])), f'{what}: the samples are not in order')
    _require(found[0][0] < start and found[0][1], f'{what} were not good before the fault')
    return found


def _service_recovery(rule: dict, samples: object, fault: tuple[dt.datetime, dt.datetime], at: Moments) -> dt.datetime:
    """The first good answer after which every other one was good too."""
    what, (start, end) = rule['recovery']['of'], fault
    found = _samples(samples, start, at, what)
    longest = max((_seconds(before, after) for (before, _), (after, _) in zip(found, found[1:])), default=0)
    _require(longest <= LONGEST_SAMPLE_GAP, f'{what} were not sampled for {longest:g} s')
    counted_from = start if rule['recovery']['from'] == 'start' else end
    last_bad = max([counted_from, *(moment for moment, ok in found if not ok)])
    recovered = next((moment for moment, _ in found if moment > last_bad), None)
    _require(recovered, f'{what} did not recover')
    _require(_seconds(recovered, found[-1][0]) >= SHORTEST_STEADY_TIME, f'{what} were not watched for {SHORTEST_STEADY_TIME} s after recovery')
    _require_limit(f'recovery of {what}', _seconds(counted_from, recovered), rule['recovery']['maxSeconds'])
    return recovered


def _finished_job(rule: dict, job: object, start: dt.datetime, at: Moments) -> dt.datetime:
    """A job that ended cleanly without finishing is as lost to the person who started it as any other."""
    _fields(job, {'id', 'startedAt', 'endedAt', 'status'}, 'the job')
    _require(isinstance(job['id'], str) and job['id'], 'the job has no ID')
    _require(job['status'] == 'completed', f'the job must finish, but it ended {job["status"]}')
    ended = at(job['endedAt'])
    _require(at(job['startedAt']) < start < ended, 'the job was not running when the fault began')
    _require_limit(f'recovery of {rule["recovery"]["of"]}', _seconds(start, ended), rule['recovery']['maxSeconds'])
    return ended


def _check_writes(writes: object, start: dt.datetime, recovered: dt.datetime, at: Moments) -> None:
    _fields(writes, {'attempted', 'acknowledged', 'found', 'firstAt', 'lastAt', 'readBackAt'}, 'the writes')
    attempted, acknowledged, found = (writes[name] for name in ('attempted', 'acknowledged', 'found'))
    _require(all(type(count) is int for count in (attempted, acknowledged, found)), 'the writes were not counted')
    _require(0 < acknowledged <= attempted, f'{acknowledged} of {attempted} writes acknowledged proves nothing')
    _require(acknowledged <= found, f'acknowledged writes lost: {acknowledged - found}')
    _require(found <= attempted, f'{found} writes found, but only {attempted} attempted')
    _require(at(writes['firstAt']) < start < at(writes['lastAt']) < at(writes['readBackAt']),
             'the writes do not span the fault, or were not read back after the last one')
    _require(at(writes['readBackAt']) >= recovered, 'the writes were read back before recovery')


def _read_inbox(inbox: object, start: dt.datetime, recovered: dt.datetime, at: Moments) -> list[str]:
    """The causes the operator was told, from a read that covers the whole fault. Nobody having looked is not silence."""
    _fields(inbox, {'from', 'until', 'count', 'messages'}, 'the read of the operator inbox')
    first, last = at(inbox['from']), at(inbox['until'])
    _require(first <= start and recovered <= last, 'the operator inbox was not read from before the fault until recovery')
    messages = inbox['messages']
    _require(isinstance(messages, list) and type(inbox['count']) is int and inbox['count'] == len(messages),
             'the operator inbox counts other messages than it shows')
    for message in messages:
        _fields(message, {'id', 'cause', 'at'}, 'a message')
        _require(message['id'], 'a message has no ID')
        _require(first <= at(message['at']) <= last, 'a message is from outside the time that was read')
    return [message['cause'] for message in messages if at(message['at']) >= start]


def _check_told(rule: dict, causes: list[str]) -> None:
    if 'notice' in rule:
        _require(rule['notice'] in causes, f'the operator must be told "{rule["notice"]}", but was told {causes or "nothing"}')
    else:
        _require(not causes, f'the operator was told {causes} about a fault that healed itself')


def _check_event(rule: dict, loss: dict, start: dt.datetime, at: Moments) -> None:
    """What a person and an agent read who ask about a loss that healed itself."""
    event, job = _fields(loss['event'], {'route', 'tool'}, 'the recorded event'), loss['job']
    by_route, by_tool = (_fields(event[reader], EVENT_FIELDS, f'the event from the {reader}') for reader in ('route', 'tool'))
    _require(by_route == by_tool, 'the route and the agent tool return different events')
    _require(isinstance(by_route['id'], str) and by_route['id'], 'the event has no ID')
    _require(by_route['what'] == rule['event'], f'the event names "{by_route["what"]}", not "{rule["event"]}"')
    _require(by_route['jobId'] == job['id'] and by_route['jobFinished'] is True, 'the event does not say that this job finished')
    _require(at(by_route['at']) >= start, 'the event is older than the fault')
    took, measured = by_route['tookSeconds'], _seconds(start, at(job['endedAt']))
    _require(type(took) in (int, float) and 0 < took <= measured, f'the event says {took} s, but the job took {measured:g} s to recover')


def _check_hands(rule: dict, loss: dict, start: dt.datetime, at: Moments) -> None:
    """Nobody acted by hand, except for the documented repair, which must have been needed and must have worked."""
    steps = loss['manualSteps']
    _require(isinstance(steps, list), 'the result does not say what people did by hand')
    done = [(_fields(step, {'step', 'at'}, 'a step')['step'], at(step['at'])) for step in steps]
    repair = rule.get('repair')
    others = [step for step, _ in done if not repair or step != repair['step']]
    _require(not others, f'somebody acted by hand: {others}')
    if not repair:
        return
    states = _fields(loss['repair'], {'before', 'after'}, 'the repair')
    before, after = (_fields(states[name], {'at', 'state'}, f'the state {name} the repair') for name in ('before', 'after'))
    _require((before['state'], after['state']) == (repair['before'], repair['after']),
             f'the repair led from {before["state"]} to {after["state"]}, not from {repair["before"]} to {repair["after"]}')
    _require(done and all(start <= at(before['at']) <= moment <= at(after['at']) for _, moment in done),
             'the documented repair was not done between the two states')
    if 'maxSeconds' in repair:
        _require_limit('the repair', _seconds(start, at(after['at'])), repair['maxSeconds'])


def _check(check: dict, seen: object, fault: tuple[dt.datetime, dt.datetime], at: Moments) -> None:
    what = check['what']
    _fields(seen, {'at', 'of', 'observed'}, f'"{what}"')
    _require(type(seen['of']) is int and seen['of'] > 0, f'{what}: nothing was looked at')
    start, end = fault
    _require(start <= at(seen['at']) and ('during' not in check or at(seen['at']) <= end), f'{what}: looked at the wrong time')
    observed = seen['observed']
    if 'same' in check:
        _require(isinstance(observed, list) and len(observed) == 2 and observed[0] and observed[0] == observed[1], f'{what}: {observed}')
        return
    _require(type(observed) is int and 0 <= observed <= seen['of'], f'{what}: {observed} of {seen["of"]} was not counted')
    _require(check.get('min', 0) <= observed <= check.get('max', observed), f'{what}: {observed}')


def _loss_fields(rule: dict) -> set[str]:
    needed = {'fault', 'writes', 'inbox', 'manualSteps', 'checks', 'job' if 'jobMustFinish' in rule else 'service'}
    return needed | {field for field, name in {'reads': 'maxReadOutageSeconds', 'event': 'event', 'repair': 'repair'}.items() if name in rule}


def _judge_loss(rule: dict, loss: object, at: Moments) -> None:
    _fields(loss, _loss_fields(rule), 'the observations')
    fault = start, _ = _fault(rule, loss['fault'], at)
    recovered = _finished_job(rule, loss['job'], start, at) if 'job' in loss else _service_recovery(rule, loss['service'], fault, at)
    if 'reads' in loss:
        good = [moment for moment, ok in _samples(loss['reads'], start, at, 'reads') if ok]
        _require(good[-1] >= recovered, 'reads were not sampled until recovery')
        _require_limit('the longest stop of reads', max(map(_seconds, good, good[1:]), default=0), rule['maxReadOutageSeconds'])
    _check_writes(loss['writes'], start, recovered, at)
    _check_told(rule, _read_inbox(loss['inbox'], start, recovered, at))
    if 'event' in loss:
        _check_event(rule, loss, start, at)
    _check_hands(rule, loss, start, at)
    _fields(loss['checks'], {check['what'] for check in rule['checks']}, 'the checks')
    for check in rule['checks']:
        _check(check, loss['checks'][check['what']], fault, at)


def _repeated(losses: dict) -> list[str]:
    """Every loss needs its own fault, job and event. One observation cannot answer for two."""
    seen = [(loss['fault']['startedAt'], loss.get('job', {}).get('id', name), loss.get('event', {}).get('route', {}).get('id', name))
            for name, loss in losses.items()]
    return ['two losses share a fault, a job or an event'] if any(len(set(values)) < len(losses) for values in zip(*seen)) else []


def proof_problems(rule: dict, proof: object, window: tuple[dt.datetime | None, dt.datetime]) -> list[str]:
    """Everything that keeps these observations from meeting the rule. `window` is when this run started, and now."""
    if not isinstance(proof, dict):
        return ['the result carries no observations of the fault and the recovery']
    try:
        _fields(proof, {'install', 'losses'}, 'the proof')
        at = _installed(rule, proof['install'], window)
        _fields(proof['losses'], set(rule['losses']), 'the losses')
    except NotShownError as error:
        return [str(error)]
    problems = []
    for name, loss in proof['losses'].items():
        try:
            _judge_loss(rule, loss, at)
        except NotShownError as error:
            problems.append(f'{name}: {error}')
        except (TypeError, AttributeError, KeyError) as error:
            problems.append(f'{name}: an observation cannot be read: {type(error).__name__}: {error}')
    return problems or _repeated(proof['losses'])
