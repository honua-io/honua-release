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
    rule['recovery'].setdefault('maxSeconds', 900)
    return rule


def installed(rule: dict) -> dict:
    parameters = {'Availability': 'Standard', 'Size': 'Small'} | rule['install']
    return {'stackId': STACK, 'createdAt': '2026-12-10T00:10:00Z', 'parameters': parameters,
            'databaseMultiAz': parameters['Availability'] == 'High'}


def _check(check: dict, at: str) -> dict:
    observed = ['a', 'a'] if 'same' in check else check.get('min', 0)
    return {'at': at, 'of': 100, 'observed': observed}


def _repair(repair: dict, start: dt.datetime) -> dict:
    return {'manualSteps': [{'step': repair['step'], 'at': moment(start, 20)}],
            'repair': {'before': {'at': moment(start, 10), 'state': repair['before']}, 'after': {'at': moment(start, 30), 'state': repair['after']}}}


def _job(rule: dict, start: dt.datetime, number: int) -> dict:
    ended = rule['recovery']['maxSeconds']
    event = {'id': f'event-{number}', 'what': rule.get('event'), 'at': moment(start, 5), 'jobId': f'job-{number}', 'jobFinished': True,
             'tookSeconds': ended - 1}
    return {'job': {'id': f'job-{number}', 'startedAt': moment(start, -60), 'endedAt': moment(start, ended), 'status': 'completed'}} \
        | ({'event': {'route': event, 'tool': dict(event)}} if 'event' in rule else {})


def _loss(rule: dict, start: dt.datetime, number: int) -> dict:
    """The service is down from 10 s after the start until it recovers, and reads miss only one sample."""
    length = rule['minFaultSeconds'] or 5
    recovered = RECOVERED_AFTER + (length if rule['recovery']['from'] == 'end' else 0)
    end = max(length, recovered, rule['recovery']['maxSeconds'] if 'jobMustFinish' in rule else 0) + 120
    samples = range(-20, end, 10)
    messages = [{'id': f'message-{number}', 'cause': rule['notice'], 'at': moment(start, 15)}] if 'notice' in rule else []
    loss = {'fault': {'startedAt': moment(start, 0), 'endedAt': moment(start, length), 'confirmedBy': 'experiment EXP1', 'confirmedAt': moment(start, 2)},
            'writes': {'attempted': 12, 'acknowledged': 10, 'found': 11, 'firstAt': moment(start, -30), 'lastAt': moment(start, end - 20),
                       'readBackAt': moment(start, end)},
            'inbox': {'from': moment(start, -10), 'until': moment(start, end), 'count': len(messages), 'messages': messages},
            'manualSteps': [], 'checks': {check['what']: _check(check, moment(start, 3)) for check in rule['checks']}}
    if 'jobMustFinish' in rule:
        loss |= _job(rule, start, number)
    else:
        loss['service'] = [{'at': moment(start, at), 'ok': not 10 <= at < recovered} for at in samples]
    if 'maxReadOutageSeconds' in rule:
        loss['reads'] = [{'at': moment(start, at), 'ok': at != 10} for at in samples]
    return loss | (_repair(rule['repair'], start) if 'repair' in rule else {})


def passing_proof(rule: dict) -> dict:
    rule = built(rule)
    return {'install': installed(rule), 'losses': {
        name: _loss(rule, FIRST_FAULT + number * BETWEEN_FAULTS, number) for number, name in enumerate(rule['losses'])}}
