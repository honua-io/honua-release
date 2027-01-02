"""Observations of a live fault case that went well, for a test to spoil."""
from __future__ import annotations

import copy
import datetime as dt

RUN_STARTED_AT = '2026-12-10T00:00:00Z'
FIRST_FAULT = dt.datetime(2026, 12, 10, 1, tzinfo=dt.timezone.utc)
BETWEEN_FAULTS = dt.timedelta(hours=2)
RECOVERED_AFTER = 40
STACK = 'arn:aws:cloudformation:us-east-1:123456789012:stack/honua-gate-lab/0a1b2c3d-0000-1111-2222-333344445555'


def moment(start: dt.datetime, seconds: float) -> str:
    return f'{start + dt.timedelta(seconds=seconds):%Y-%m-%dT%H:%M:%SZ}'


def built(rule: dict) -> dict:
    """The rule once a live run has measured its limits."""
    rule = copy.deepcopy(rule)
    rule.pop('provisional', None)
    rule.pop('unconfirmed', None)
    rule['recovery'].setdefault('maxSeconds', 950)
    if 'repair' in rule:
        rule['repair'].setdefault('maxSeconds', 900)
    return rule


def installed(rule: dict, stack: str = STACK, created: str = '2026-12-10T00:10:00Z') -> dict:
    parameters = {'Availability': 'Standard', 'Size': 'Small'} | rule['install']
    return {'stackId': stack, 'createdAt': created, 'parameters': parameters, 'databaseMultiAz': parameters['Availability'] == 'High'}


BEFORE = -310


def sampled(start: dt.datetime, times: range, bad: range = range(0)) -> list[dict]:
    return [{'at': moment(start, at), 'requests': 5, 'failures': 5 if at in bad else 0} for at in times]


def _seen(effect: dict) -> dict:
    """The planned effect: the first allowed value, one zone for `same` and another one for `not`."""
    examples = {'same': lambda _: 'zone-a', 'not': lambda _: 'zone-b', 'min': int, 'atLeast': lambda _: 1, 'without': lambda _: '',
                'startsWith': lambda text: text + '1'}
    return {field: expected[0] if isinstance(expected, list) else next(examples[name](value) for name, value in expected.items())
            for field, expected in effect.items()}


def _writes(start: dt.datetime, over: float) -> dict:
    """One write before, during and after the loss, one stored without an answer and one that was refused."""
    times = {'before': (-30, -29), 'during': (4, 5), 'after': (over + 5, over + 6), 'unanswered': (2, None), 'refused': (3, None)}
    return {'writes': [{'id': name, 'sentAt': moment(start, sent), 'acknowledgedAt': answered and moment(start, answered)}
                       for name, (sent, answered) in times.items()],
            'stored': {'at': moment(start, over + 310), 'ids': ['before', 'during', 'after', 'unanswered']}}


def _check(check: dict, start: dt.datetime, length: float, over: float) -> dict:
    when = {'from': moment(start, 0), 'until': moment(start, length)} if 'during' in check else {'at': moment(start, over)}
    return when | {'of': 100, 'observed': ['a', 'a'] if 'same' in check else check.get('min', 0)}


def _repair(repair: dict, start: dt.datetime) -> dict:
    return {'manualSteps': [{'step': repair['step'], 'at': moment(start, 20)}],
            'repair': {'before': {'at': moment(start, 10), 'state': repair['before']}, 'after': {'at': moment(start, 30), 'state': repair['after']}}}


def _job(rule: dict, start: dt.datetime, number: int) -> dict:
    ended = rule['recovery']['maxSeconds']
    event = {'id': f'event-{number}', 'what': rule.get('event'), 'at': moment(start, 5), 'jobId': f'job-{number}', 'jobFinished': True,
             'tookSeconds': ended - 1}
    return {'job': {'id': f'job-{number}', 'task': f'effect-{number}', 'startedAt': moment(start, -60), 'endedAt': moment(start, ended),
                    'status': 'completed'}} | ({'event': {'route': event, 'tool': dict(event)}} if 'event' in rule else {})


def _service(rule: dict, start: dt.datetime, back: int, over: int) -> dict:
    """Requests fail from 10 s after the fault until everything is back. A new install answers from its first moment."""
    if 'onNewInstall' in rule['recovery']:
        return {'service': sampled(start, range(35, over + 320, 10)),
                'newInstall': installed(rule, STACK.replace('lab', 'lab-restored'), moment(start, 25))}
    return {'service': sampled(start, range(BEFORE, over + 310, 10), range(0) if 'neverFails' in rule['recovery'] else range(10, back, 10))}


def _loss(rule: dict, name: str, number: int) -> dict:
    start, length, planned = FIRST_FAULT + number * BETWEEN_FAULTS, rule['minFaultSeconds'] or 5, rule['losses'][name]
    back = rule['recovery']['maxSeconds'] if 'jobMustFinish' in rule else RECOVERED_AFTER + (length if rule['recovery']['from'] == 'end' else 0)
    over = max(length, back)
    messages = [{'id': f'message-{number}', 'cause': rule['notice'], 'at': moment(start, 15)}] if 'notice' in rule else []
    loss = {'fault': {'startedAt': moment(start, 0), 'endedAt': moment(start, length), 'effect': {
                'source': planned['source'], 'id': f'effect-{number}', 'at': moment(start, 2), 'seen': _seen(planned['effect'])}},
            'inbox': {'from': moment(start, -10), 'until': moment(start, over + 300), 'count': len(messages), 'messages': messages},
            'manualSteps': [], 'checks': {check['what']: _check(check, start, length, over) for check in rule['checks']}} | _writes(start, over)
    loss |= _job(rule, start, number) if 'jobMustFinish' in rule else _service(rule, start, back, over)
    if 'before' in planned:
        loss['fault']['before'] = {'at': moment(start, -60), 'seen': _seen(planned['before'])}
    if 'maxReadOutageSeconds' in rule:
        loss['reads'] = sampled(start, range(BEFORE, over + 310, 10), range(10, 20, 10))
    return loss | (_repair(rule['repair'], start) if 'repair' in rule else {})


def passing_proof(rule: dict) -> dict:
    rule = built(rule)
    return {'install': installed(rule), 'losses': {
        name: _loss(rule, name, number) for number, name in enumerate(rule['losses'])}}
