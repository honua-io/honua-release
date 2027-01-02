"""Termination protection is turned off for a gate run's own stack in the gate account, and for nothing else."""
from __future__ import annotations

import pytest

from gate_stack_protection import turn_off_termination_protection
from launch_stack_observations import ObservationError

ACCOUNT = '000000000000'
ROLE = f'arn:aws:iam::{ACCOUNT}:role/HonuaGateCloudFormation'
TAGS = [{'Key': 'HonuaGate', 'Value': 'true'}, {'Key': 'HonuaGateAttempt', 'Value': '1'}]


def stack(name='honua-gate-1', **changes):
    return {'StackName': name, 'StackId': f'arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/{name}/1',
            'Tags': TAGS, 'EnableTerminationProtection': True, **changes}


def turn_off(target, role=ROLE):
    calls = []
    try:
        turn_off_termination_protection(lambda *command: calls.append(command), target, role)
    except ObservationError as error:
        return calls, str(error)
    return calls, None


def test_a_gate_runs_own_stack_is_unprotected_by_its_unique_id():
    assert turn_off(stack()) == ([(
        'cloudformation', 'update-termination-protection', '--no-enable-termination-protection',
        '--stack-name', stack()['StackId'])], None)


def test_an_unprotected_stack_is_left_as_it_is():
    assert turn_off(stack(EnableTerminationProtection=False)) == ([], None)


@pytest.mark.parametrize('target, role, reason', [
    (stack('honua-dogfood'), ROLE, 'not named as a gate stack'),
    (stack('honua-r11'), ROLE, 'not named as a gate stack'),
    (stack('honua-gate-1', StackId=stack('honua-dogfood')['StackId']), ROLE, 'not named as a gate stack'),
    (stack('honua-dogfood', StackId=stack('honua-gate-1')['StackId']), ROLE, 'not named as a gate stack'),
    (stack(StackId='honua-gate-1'), ROLE, 'not named as a gate stack'),
    (stack(Tags=[]), ROLE, 'tags of a gate run'),
    (stack(Tags=TAGS[:1]), ROLE, 'tags of a gate run'),
    (stack(Tags=TAGS[1:]), ROLE, 'tags of a gate run'),
    (stack(ParentId='parent'), ROLE, 'nested'),
    (stack(), ROLE.replace(ACCOUNT, '111111111111'), 'not in the gate account'),
    (stack(), '', 'not in the gate account'),
])
def test_any_other_stack_is_refused_without_a_call(target, role, reason):
    calls, refusal = turn_off(target, role)
    assert calls == [] and reason in refusal
