"""A driver run cannot forget an earlier live run for the same candidate."""
from __future__ import annotations

import json

import pytest

import driver_history as history
import release_promise_v2 as promise

LOCK = b'{"components": {}}'
CANDIDATE = promise.candidate_id(LOCK)
OWN_RUN = 9


def driver_run(run_id: int, **changes) -> dict:
    return {'id': run_id, 'html_url': f'run-{run_id}', 'created_at': f'2026-12-{run_id:02}T10:00:00Z', 'run_attempt': 1,
            'display_title': f'Release gates {CANDIDATE} (with live AWS)'} | changes


@pytest.fixture
def github(monkeypatch):
    """Serve these driver runs, each with one job and a verdict that names its run."""
    answers = {'runs': [], 'jobs': [{'name': 'lock'}], 'missing': 0}

    def get(url, token):
        if '/jobs?' in url:
            return {'jobs': answers['jobs'], 'total_count': len(answers['jobs'])}
        return {'workflow_runs': answers['runs'], 'total_count': len(answers['runs']) + answers['missing']}

    monkeypatch.setattr(history.window, '_get', get)
    monkeypatch.setattr(history.window, '_promise_receipt', lambda source, run_id, token: {'verdict': run_id})
    return answers


def test_every_other_live_run_of_the_candidate_is_read_oldest_first(github):
    github['runs'] = [driver_run(OWN_RUN), driver_run(3), driver_run(2),
                      driver_run(4, display_title=f'Release gates {CANDIDATE} (without live AWS)'),
                      driver_run(5, display_title=f'Release gates sha256:{"0" * 64} (with live AWS)')]
    assert history.earlier_verdicts(CANDIDATE, OWN_RUN, 'token') == [
        {'run': 'run-2', 'verdict': {'verdict': 2}}, {'run': 'run-3', 'verdict': {'verdict': 3}}]


def test_a_run_repeated_in_place_has_no_readable_verdict(github):
    github['runs'] = [driver_run(2, run_attempt=2)]
    assert history.earlier_verdicts(CANDIDATE, OWN_RUN, 'token') == [{'run': 'run-2', 'verdict': None}]


def test_a_dispatch_that_was_replaced_while_it_waited_ran_nothing(github):
    github.update(runs=[driver_run(2, conclusion='cancelled')], jobs=[])
    assert history.earlier_verdicts(CANDIDATE, OWN_RUN, 'token') == []


@pytest.mark.parametrize('missing', [0, 1])
def test_a_history_that_is_not_whole_writes_nothing(github, tmp_path, monkeypatch, missing):
    lock, out = tmp_path / 'platform-lock.json', tmp_path / 'earlier.json'
    lock.write_bytes(LOCK)
    github.update(runs=[driver_run(2)], missing=missing)
    monkeypatch.setenv('GH_TOKEN', 'token')
    code = history.main(['--platform-lock', str(lock), '--run-id', str(OWN_RUN), '--out', str(out)])
    assert (code, out.exists()) == ((1, False) if missing else (0, True))
    assert missing or len(json.loads(out.read_text())) == 1
