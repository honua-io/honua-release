"""Whether the observations of a live fault case meet the rule in the gate plan.

The live suite reports what it saw and when. Every conclusion is computed here: how long the fault lasted, when the service
was back, which writes were lost, who was told. What a suite concludes by itself has no field, so it cannot count."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
import re
from typing import Callable, NamedTuple

from release_promise_v2 import instant

STACK_ID = re.compile(r'arn:aws[a-z-]*:cloudformation:[a-z0-9-]+:[0-9]{12}:stack/[A-Za-z][A-Za-z0-9-]*/[0-9a-f-]{36}')
LONGEST_SAMPLE_GAP = 10
WATCHED_AFTERWARDS = 300
EVENT_FIELDS = frozenset({'id', 'what', 'at', 'jobId', 'jobFinished', 'tookSeconds'})
Moments = Callable[[object], dt.datetime]


class Sample(NamedTuple):
    at: dt.datetime
    failed: float

    @property
    def good(self) -> bool:
        return self.failed == 0


@dataclass(frozen=True)
class Incident:
    """One loss, from the fault until everything that it disturbed was back."""
    start: dt.datetime
    fault_end: dt.datetime
    over: dt.datetime

    @property
    def watched_until(self) -> dt.datetime:
        return self.over + dt.timedelta(seconds=WATCHED_AFTERWARDS)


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


def _created(rule: dict, install: object, at: Moments) -> dt.datetime:
    """The install as CloudFormation and the database describe it, whatever variant the suite was asked to test."""
    _fields(install, {'stackId', 'createdAt', 'parameters', 'databaseMultiAz'}, 'the install')
    _require(STACK_ID.fullmatch(str(install['stackId'])), 'the install names no CloudFormation stack')
    parameters = install['parameters'] if isinstance(install['parameters'], dict) else {}
    for name, value in rule['install'].items():
        _require(parameters.get(name) == value, f'the install has {name} {parameters.get(name)}, not {value}')
    _require(install['databaseMultiAz'] is (parameters.get('Availability') == 'High'),
             f'the install says Availability {parameters.get("Availability")}, but its database says otherwise')
    return at(install['createdAt'])


def _installed(rule: dict, install: object, window: tuple[dt.datetime | None, dt.datetime]) -> Moments:
    started, ended = window
    _require(started, 'nobody could read when this run started')
    created = _created(rule, install, _moments(dt.datetime.min.replace(tzinfo=dt.timezone.utc), ended))
    return _moments(max(created, started), ended)


def _is_expected(expected: object, value: object, seen: dict) -> bool:
    if isinstance(expected, list):
        return any(type(value) is type(allowed) and value == allowed for allowed in expected)
    [(comparison, other)] = expected.items()
    if comparison in ('min', 'atLeast'):
        least = other if comparison == 'min' else seen[other]
        return type(value) is int and type(least) is int and value >= least > 0
    if not isinstance(value, str):
        return False
    if comparison == 'without':
        return other.lower() not in value.lower()
    return bool(value) and {'same': value == seen.get(other), 'not': value != seen.get(other), 'startsWith': value.startswith(other)}[comparison]


def _check_effect(name: str, planned: dict, fault: dict) -> None:
    """The fault counts only by the effect that the plan names for it, which no other fault leaves."""
    effect = _fields(fault['effect'], {'source', 'id', 'at', 'seen'}, 'the effect of the fault')
    _require(effect['source'] == planned['source'], f'the effect of the fault must be read from {planned["source"]}')
    _require(isinstance(effect['id'], str) and effect['id'], 'the effect of the fault has no ID')
    seen = dict(_fields(effect['seen'], set(planned['effect']), 'the effect of the fault'))
    if 'before' in planned:
        seen |= _fields(fault['before']['seen'], set(planned['before']), 'the state before the fault')
    for field, expected in (planned['effect'] | planned.get('before', {})).items():
        _require(_is_expected(expected, seen[field], seen), f'{field} {seen[field]} does not show that {name}')


def _fault(rule: dict, name: str, fault: object, at: Moments) -> tuple[dt.datetime, dt.datetime]:
    planned = rule['losses'][name]
    _fields(fault, {'startedAt', 'endedAt', 'effect'} | ({'before'} & set(planned)), 'the fault')
    start, end = at(fault['startedAt']), at(fault['endedAt'])
    _check_effect(name, planned, fault)
    _require(start <= at(fault['effect']['at']) <= end, 'the effect was not seen while the fault lasted')
    if 'before' in planned:
        before = at(_fields(fault['before'], {'at', 'seen'}, 'the state before the fault')['at'])
        _require(0 < _seconds(before, start) <= rule['baselineSeconds'], 'the state before the fault was not read shortly before it')
    _require(_seconds(start, end) >= rule['minFaultSeconds'],
             f'the fault lasted {_seconds(start, end):g} s, less than the {rule["minFaultSeconds"]} s that the plan demands')
    return start, end


def _failed_share(sample: object, what: str) -> float:
    _fields(sample, {'at', 'requests', 'failures'}, 'a sample')
    requests, failures = sample['requests'], sample['failures']
    _require(type(requests) is int and type(failures) is int and 0 <= failures <= requests, f'{what}: a sample was not counted')
    _require(requests, f'{what}: a sample without a request shows nothing')
    return failures / requests


def _samples(samples: object, at: Moments, what: str) -> list[Sample]:
    """Each sample counts the requests since the one before it."""
    _require(isinstance(samples, list) and samples, f'{what} were not sampled')
    shares = [_failed_share(sample, what) for sample in samples]
    found = [Sample(at(sample['at']), share) for sample, share in zip(samples, shares)]
    gaps = [_seconds(before.at, after.at) for before, after in zip(found, found[1:])]
    _require(all(gap > 0 for gap in gaps), f'{what}: the samples are not in order')
    _require(max(gaps, default=0) <= LONGEST_SAMPLE_GAP, f'{what} were not sampled for {max(gaps, default=0):g} s')
    return found


def _require_good_before(rule: dict, found: list[Sample], start: dt.datetime, what: str) -> None:
    """A product that was already failing says nothing about the fault."""
    _require(_seconds(found[0].at, start) >= rule['baselineSeconds'], f'{what} were not watched for {rule["baselineSeconds"]} s before the fault')
    _require(all(sample.good for sample in found if sample.at <= start), f'{what} were already failing before the fault')


def _check_felt(rule: dict, found: list[Sample], fault: tuple[dt.datetime, dt.datetime]) -> None:
    """What recovers when a fault ends must have failed in every sample that lies wholly inside the fault."""
    share, (start, end) = rule['recovery']['failureShare'], fault
    inside = [after for before, after in zip(found, found[1:]) if start <= before.at and after.at <= end]
    working = [sample for sample in inside if sample.failed < share]
    _require(inside and not working, f'{rule["recovery"]["of"]} did not fail for the whole fault: '
             f'in {len(working)} of {len(inside)} samples less than {share:.0%} failed')


def _check_new_install(rule: dict, loss: dict, start: dt.datetime, at: Moments) -> None:
    created = _created(rule, loss['newInstall'], at)
    _require(start <= created <= at(loss['repair']['after']['at']), 'the new install was not created by the repair')


def _service_recovery(rule: dict, loss: dict, fault: tuple[dt.datetime, dt.datetime], at: Moments) -> dt.datetime:
    """The first good answer after which every other one was good too."""
    recovery, found = rule['recovery'], _samples(loss['service'], at, rule['recovery']['of'])
    what, (start, end) = recovery['of'], fault
    if 'onNewInstall' in recovery:
        _check_new_install(rule, loss, start, at)
        ready = at(loss['repair']['after']['at'])
        _require(start < found[0].at and _seconds(ready, found[0].at) <= LONGEST_SAMPLE_GAP, f'{what} were not sampled from the end of the repair')
    else:
        _require_good_before(rule, found, start, what)
    if 'neverFails' in recovery:
        _require(all(sample.good for sample in found), f'{what} failed')
    if recovery['from'] == 'end':
        _check_felt(rule, found, fault)
    counted_from = start if recovery['from'] == 'start' else end
    last_bad = max([counted_from, *(sample.at for sample in found if not sample.good)])
    recovered = next((sample.at for sample in found if sample.at > last_bad), None)
    _require(recovered, f'{what} did not recover')
    if 'maxSeconds' in recovery:
        _require_limit(f'recovery of {what}', _seconds(counted_from, recovered), recovery['maxSeconds'])
    return recovered


def _finished_job(rule: dict, loss: dict, start: dt.datetime, at: Moments) -> dt.datetime:
    """A job that ended cleanly without finishing is as lost to the person who started it as any other."""
    job = _fields(loss['job'], {'id', 'task', 'startedAt', 'endedAt', 'status'}, 'the job')
    _require(isinstance(job['id'], str) and job['id'], 'the job has no ID')
    _require(job['task'] == loss['fault']['effect']['id'], 'the job did not run on the task that was lost')
    _require(job['status'] == 'completed', f'the job must finish, but it ended {job["status"]}')
    ended = at(job['endedAt'])
    _require(at(job['startedAt']) < start < ended, 'the job was not running when the fault began')
    _require_limit(f'recovery of {rule["recovery"]["of"]}', _seconds(start, ended), rule['recovery']['maxSeconds'])
    return ended


def _incident(rule: dict, name: str, loss: dict, at: Moments) -> Incident:
    start, end = _fault(rule, name, loss['fault'], at)
    recovered = _finished_job(rule, loss, start, at) if 'job' in loss else _service_recovery(rule, loss, (start, end), at)
    repaired = [at(loss['repair']['after']['at'])] if 'repair' in loss else []
    incident = Incident(start, end, max(end, recovered, *repaired))
    if 'service' in loss:
        _require(at(loss['service'][-1]['at']) >= incident.watched_until,
                 f'{rule["recovery"]["of"]} were not watched for {WATCHED_AFTERWARDS} s after everything was back')
    return incident


def _check_reads(rule: dict, reads: object, incident: Incident, at: Moments) -> None:
    found = _samples(reads, at, 'reads')
    _require_good_before(rule, found, incident.start, 'reads')
    _require(found[-1].good and found[-1].at >= incident.watched_until, 'reads were not good and watched until the end')
    good = [sample.at for sample in found if sample.good]
    _require_limit('the longest stop of reads', max(map(_seconds, good, good[1:]), default=0), rule['maxReadOutageSeconds'])


def _check_writes(rule: dict, loss: dict, incident: Incident, at: Moments) -> None:
    """Writes are compared by ID, so that a stored write nobody was promised cannot stand in for a lost one."""
    writes, stored = loss['writes'], _fields(loss['stored'], {'at', 'ids'}, 'the stored writes')
    _require(isinstance(writes, list) and writes, 'no write was attempted')
    sent = {_fields(write, {'id', 'sentAt', 'acknowledgedAt'}, 'a write')['id']: at(write['sentAt']) for write in writes}
    _require(len(sent) == len(writes) and all(isinstance(name, str) and name for name in sent), 'the writes need different IDs')
    acknowledged = {write['id']: at(write['acknowledgedAt']) for write in writes if write['acknowledgedAt'] is not None}
    _require(all(sent[name] <= moment for name, moment in acknowledged.items()), 'a write was acknowledged before it was sent')
    kept = stored['ids']
    _require(isinstance(kept, list) and set(kept) <= set(sent) and len(set(kept)) == len(kept), 'other writes were stored than were sent')
    lost = sorted(set(acknowledged) - set(kept))
    _require(not lost, f'acknowledged writes lost: {lost}')
    _require(at(stored['at']) >= max(incident.watched_until, *sent.values(), *acknowledged.values()), 'the stored writes were read too early')
    until = incident.fault_end if rule['minFaultSeconds'] else incident.over
    during = sent if 'writesStop' in rule else acknowledged
    _require(any(moment < incident.start for moment in acknowledged.values()), 'no write was acknowledged before the fault')
    _require(any(incident.start <= moment <= until for moment in during.values()),
             f'no write was {"attempted" if "writesStop" in rule else "acknowledged"} during the fault')
    _require(any(sent[name] >= incident.over for name in acknowledged), 'no write was acknowledged after everything was back')


def _read_inbox(inbox: object, incident: Incident, at: Moments) -> list[str]:
    """The causes the operator was told, from a read that covers the whole fault. Nobody having looked is not silence."""
    _fields(inbox, {'from', 'until', 'count', 'messages'}, 'the read of the operator inbox')
    first, last = at(inbox['from']), at(inbox['until'])
    _require(first <= incident.start and incident.watched_until <= last, 'the operator inbox was not read from before the fault until the end')
    messages = inbox['messages']
    _require(isinstance(messages, list) and type(inbox['count']) is int and inbox['count'] == len(messages),
             'the operator inbox counts other messages than it shows')
    for message in messages:
        _fields(message, {'id', 'cause', 'at'}, 'a message')
        _require(message['id'], 'a message has no ID')
        _require(first <= at(message['at']) <= last, 'a message is from outside the time that was read')
    return [message['cause'] for message in messages if at(message['at']) >= incident.start]


def _check_told(rule: dict, causes: list[str]) -> None:
    if 'notice' in rule:
        _require(rule['notice'] in causes, f'the operator must be told "{rule["notice"]}", but was told {causes or "nothing"}')
    else:
        _require(not causes, f'the operator was told {causes} about a fault that healed itself')


def _check_event(rule: dict, loss: dict, incident: Incident, at: Moments) -> None:
    """What a person and an agent read who ask about a loss that healed itself."""
    event, job = _fields(loss['event'], {'route', 'tool'}, 'the recorded event'), loss['job']
    by_route, by_tool = (_fields(event[reader], EVENT_FIELDS, f'the event from the {reader}') for reader in ('route', 'tool'))
    _require(by_route == by_tool, 'the route and the agent tool return different events')
    _require(isinstance(by_route['id'], str) and by_route['id'], 'the event has no ID')
    _require(by_route['what'] == rule['event'], f'the event names "{by_route["what"]}", not "{rule["event"]}"')
    _require(by_route['jobId'] == job['id'] and by_route['jobFinished'] is True, 'the event does not say that this job finished')
    _require(incident.start <= at(by_route['at']) <= incident.watched_until, 'the event is not from the time of the fault')
    took, measured = by_route['tookSeconds'], _seconds(incident.start, at(job['endedAt']))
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


def _check(check: dict, seen: object, incident: Incident, at: Moments) -> None:
    """A check of the fault counts from its start to its end. A check of the end state is taken when everything is back."""
    what, during = check['what'], 'during' in check
    _fields(seen, {'of', 'observed'} | ({'from', 'until'} if during else {'at'}), f'"{what}"')
    if during:
        first, last = at(seen['from']), at(seen['until'])
        _require(incident.start <= first and last <= incident.fault_end
                 and _seconds(first, last) >= _seconds(incident.start, incident.fault_end) - 2 * LONGEST_SAMPLE_GAP, f'{what}: not counted for the whole fault')
    else:
        _require(at(seen['at']) >= incident.over, f'{what}: looked at before everything was back')
    _require(type(seen['of']) is int and seen['of'] >= check.get('of', 1), f'{what}: looked at {seen["of"]}, needed {check.get("of", 1)}')
    observed = seen['observed']
    if 'same' in check:
        _require(isinstance(observed, list) and len(observed) == 2 and observed[0] and observed[0] == observed[1], f'{what}: {observed}')
        return
    _require(type(observed) is int and 0 <= observed <= seen['of'], f'{what}: {observed} of {seen["of"]} was not counted')
    _require(check.get('min', 0) <= observed <= check.get('max', observed), f'{what}: {observed}')


def _loss_fields(rule: dict) -> set[str]:
    needed = {'fault', 'writes', 'stored', 'inbox', 'manualSteps', 'checks', 'job' if 'jobMustFinish' in rule else 'service'}
    optional = {'reads': 'maxReadOutageSeconds', 'event': 'event', 'repair': 'repair'}
    return needed | {field for field, name in optional.items() if name in rule} | ({'newInstall'} if 'onNewInstall' in rule['recovery'] else set())


def _judge_loss(rule: dict, name: str, loss: object, at: Moments) -> Incident:
    _fields(loss, _loss_fields(rule), 'the observations')
    incident = _incident(rule, name, loss, at)
    if 'reads' in loss:
        _check_reads(rule, loss['reads'], incident, at)
    _check_writes(rule, loss, incident, at)
    _check_told(rule, _read_inbox(loss['inbox'], incident, at))
    if 'event' in loss:
        _check_event(rule, loss, incident, at)
    _check_hands(rule, loss, incident.start, at)
    _fields(loss['checks'], {check['what'] for check in rule['checks']}, 'the checks')
    for check in rule['checks']:
        _check(check, loss['checks'][check['what']], incident, at)
    return incident


def _repeated(losses: dict, incidents: list[Incident]) -> list[str]:
    """Every loss needs its own time, job and event. One observation cannot answer for two."""
    ordered = sorted(incidents, key=lambda incident: incident.start)
    seen = [(loss['fault']['effect']['id'], loss.get('job', {}).get('id', name), loss.get('event', {}).get('route', {}).get('id', name))
            for name, loss in losses.items()]
    if any(after.start < before.watched_until for before, after in zip(ordered, ordered[1:])):
        return ['one loss began before the watch over the other had ended']
    return ['two losses share an effect, a job or an event'] if any(len(set(values)) < len(losses) for values in zip(*seen)) else []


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
    problems, incidents = [], []
    for name, loss in proof['losses'].items():
        try:
            incidents.append(_judge_loss(rule, name, loss, at))
            _require('newInstall' not in loss or loss['newInstall']['stackId'] != proof['install']['stackId'], 'the new install is the old one')
        except NotShownError as error:
            problems.append(f'{name}: {error}')
        except (TypeError, AttributeError, KeyError) as error:
            problems.append(f'{name}: an observation cannot be read: {type(error).__name__}: {error}')
    return problems or _repeated(proof['losses'], incidents)
