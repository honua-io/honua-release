"""The run of a gate stack is found in each form of its tag, and an unknown run is never taken for a finished one."""
from __future__ import annotations

import subprocess

import pytest

import gate_run_status
from gate_run_status import read_run_status, run_is_in_progress
from launch_stack_observations import ObservationError


@pytest.mark.parametrize('attempt', ['5277', '5277-2', 'run-5277-attempt-1', '527701-1', '527712'])
@pytest.mark.parametrize('status, in_progress', [('completed', False), ('in_progress', True), ('queued', True)])
def test_every_form_of_the_tag_leads_to_its_run(attempt, status, in_progress):
    assert run_is_in_progress(attempt, {'5277': status}.get) is in_progress


@pytest.mark.parametrize('attempt', ['', 'local', 'run-', '9999-1'])
def test_a_tag_without_a_known_run_is_an_error(attempt):
    with pytest.raises(ObservationError, match='names no run|has no run'):
        run_is_in_progress(attempt, {'5277': 'completed'}.get)


def test_only_a_missing_run_is_absent_and_any_other_failure_is_an_error(monkeypatch):
    def answer(code, out='', err=''):
        monkeypatch.setattr(gate_run_status.subprocess, 'run',
                            lambda command, **_options: subprocess.CompletedProcess(command, code, out, err))

    answer(0, 'in_progress\n')
    assert read_run_status('1') == 'in_progress'
    answer(1, err='gh: Not Found (HTTP 404)')
    assert read_run_status('1') is None
    for failure in ((1, '', 'gh: Server Error (HTTP 502)'), (0, '', '')):
        answer(*failure)
        with pytest.raises(ObservationError, match='could not be read'):
            read_run_status('1')
