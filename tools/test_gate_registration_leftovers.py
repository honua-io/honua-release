"""Registrations of a hard-kill install that outlive it turn the leftover report red and are named in it."""
from __future__ import annotations

import pytest

import clean_gate_leftovers as tool
from gate_leftovers.registrations import REMOVE_REASON
from gate_leftovers_fake import ACCOUNT, GATE, PROTECTED_STACK, FakeAccount
from gate_leftovers_runs import Runs

LIVE = 'honua-gate-run-9'


@pytest.fixture
def runs(tmp_path, monkeypatch):
    monkeypatch.setenv(tool.PROTECTED_VARIABLE, PROTECTED_STACK)
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    return Runs(FakeAccount(), tmp_path)


@pytest.mark.parametrize('live_too', [False, True])
def test_a_registration_without_a_live_install_is_red_and_named(runs, capsys, live_too):
    if live_too:
        runs.aws.add_stack(LIVE, status='CREATE_COMPLETE')
    runs.aws.register(GATE)

    kept = runs.list().kept

    assert runs.code == 1
    assert kept['mi-1'] == kept['activation-of-mi-1'] == REMOVE_REASON
    printed = capsys.readouterr().out
    assert '2 registrations with Systems Manager are left' in printed and 'mi-1' not in printed


def test_a_registration_that_outlived_its_deleted_install_is_red_and_named(runs):
    deleted = 'honua-gate-run-8'
    runs.aws.add_stack(deleted, status='DELETE_COMPLETE')
    runs.aws.register(deleted)

    kept = runs.list().kept

    assert runs.code == 1
    assert kept['mi-1'] == kept['activation-of-mi-1'] == REMOVE_REASON


def test_a_registration_of_a_live_install_is_not_reported(runs):
    runs.aws.add_stack(LIVE, status='CREATE_COMPLETE')
    runs.aws.register(LIVE)
    runs.aws.tagged.append(f'arn:aws:ssm:us-east-1:{ACCOUNT}:managed-instance/mi-1')

    kept = runs.list().kept

    assert runs.code == 0
    assert not [name for name in kept if 'mi-1' in name]


@pytest.mark.parametrize('change', [{'gate_tags': {}}, {'role': 'another-role'}], ids=['no gate tag', 'another role'])
def test_the_gate_tag_or_the_agent_role_is_enough(runs, change):
    runs.aws.register(GATE, **change)

    assert runs.list().kept['mi-1'] == REMOVE_REASON and runs.code == 1
    assert runs.kept['activation-of-mi-1'] == REMOVE_REASON


def test_what_has_neither_is_not_the_gates(runs):
    runs.aws.register('someone-elses', role='another-role', gate_tags={})

    assert 'mi-1' not in runs.list().kept and runs.code == 0


@pytest.mark.parametrize('operation', ['describe-instance-information', 'describe-activations'])
def test_a_refused_read_is_red(runs, operation):
    runs.aws.failing[operation] = 'AccessDeniedException'

    assert runs.list().kept['(all)'] == 'could not be read' and runs.code == 1


@pytest.mark.parametrize('operation', ['_describe_instance_information', '_describe_activations'])
def test_a_cut_off_read_is_red(runs, monkeypatch, operation):
    monkeypatch.setattr(runs.aws, operation, lambda _args: {'NextToken': 'more'})

    assert runs.list().kept['(all)'] == 'could not be read' and runs.code == 1
