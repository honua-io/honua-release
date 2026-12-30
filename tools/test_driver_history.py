"""A driver run cannot forget an earlier live run for the same candidate."""
from __future__ import annotations

import json

import pytest

import driver_history as history
import release_promise_v2 as promise

DIGEST, OTHER_LOCK = 'sha256:' + 'd' * 64, 'sha256:' + '0' * 64
LOCK = json.dumps({'components': {'honua-server': {'artifacts': [{'kind': 'image', 'digest': DIGEST}]}}}).encode()
CANDIDATE = promise.Candidate.from_lock(LOCK)
OWN_RUN = 9
WORKED = {'name': 'lock', 'conclusion': 'success', 'steps': [{'name': 'Set up job', 'conclusion': 'success'}]}


def driver_run(run_id: int, **changes) -> dict:
    return {'id': run_id, 'html_url': f'run-{run_id}', 'created_at': f'2026-12-{run_id:02}T10:00:00Z', 'run_attempt': 1, 'conclusion': 'failure',
            'triggering_actor': {'login': 'someone'}, 'display_title': f'Release gates {CANDIDATE.id} image {DIGEST} (with live AWS)'} | changes


@pytest.fixture
def github(monkeypatch):
    """Serve these driver runs, each with one job and a verdict that names its run."""
    answers = {'runs': [], 'jobs': [WORKED], 'missing': 0}

    def get(url, token):
        if '/jobs?' in url:
            return {'jobs': answers['jobs'], 'total_count': len(answers['jobs'])}
        return {'workflow_runs': answers['runs'], 'total_count': len(answers['runs']) + answers['missing']}

    monkeypatch.setattr(history.window, '_get', get)
    monkeypatch.setattr(history.window, '_promise_receipt', lambda source, run_id, token: {'verdict': run_id})
    return answers


def test_every_other_live_run_of_the_server_image_is_read_oldest_first(github):
    github['runs'] = [driver_run(OWN_RUN), driver_run(3, display_title=f'Release gates {OTHER_LOCK} image {DIGEST} (with live AWS)'),
                      driver_run(2), driver_run(4, display_title=f'Release gates {CANDIDATE.id} (without live AWS)'),
                      driver_run(5, display_title=f'Release gates {OTHER_LOCK} image {OTHER_LOCK} (with live AWS)')]
    assert history.earlier_runs(CANDIDATE, OWN_RUN, 'token') == {'neverBegan': [], 'verdicts': [
        {'run': 'run-2', 'verdict': {'verdict': 2}}, {'run': 'run-3', 'verdict': {'verdict': 3}}]}


def test_a_run_repeated_in_place_has_no_readable_verdict(github):
    github['runs'] = [driver_run(2, run_attempt=2)]
    assert history.earlier_runs(CANDIDATE, OWN_RUN, 'token')['verdicts'] == [{'run': 'run-2', 'verdict': None}]


REFUSED = {'name': 'lock', 'conclusion': 'failure', 'steps': [
    {'name': 'Refuse a lock its source commit does not derive', 'conclusion': 'failure'}]}


@pytest.mark.parametrize(('jobs', 'reason'), [
    ([], 'cancelled before any step ran'), ([REFUSED, WORKED | {'name': 'verdict'}], 'its inputs were refused')])
def test_a_dispatch_that_never_began_is_listed_apart(github, jobs, reason):
    github.update(runs=[driver_run(2, conclusion='cancelled')], jobs=jobs)
    assert history.earlier_runs(CANDIDATE, OWN_RUN, 'token') == {
        'verdicts': [], 'neverBegan': [{'run': 'run-2', 'actor': 'someone', 'reason': reason}]}


@pytest.mark.parametrize('missing', [0, 1])
def test_a_history_that_is_not_whole_writes_nothing(github, tmp_path, monkeypatch, missing):
    lock, out = tmp_path / 'platform-lock.json', tmp_path / 'earlier.json'
    lock.write_bytes(LOCK)
    github.update(runs=[driver_run(2)], missing=missing)
    monkeypatch.setenv('GH_TOKEN', 'token')
    code = history.main(['--platform-lock', str(lock), '--run-id', str(OWN_RUN), '--out', str(out)])
    assert (code, out.exists()) == ((1, False) if missing else (0, True))
    assert missing or len(json.loads(out.read_text())['verdicts']) == 1
