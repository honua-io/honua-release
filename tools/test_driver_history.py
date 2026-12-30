"""A driver run cannot forget an earlier live run for the same candidate."""
from __future__ import annotations

import json
from urllib.error import HTTPError

import pytest

import driver_history as history
import release_promise_v2 as promise

DIGEST, OTHER_LOCK = 'sha256:' + 'd' * 64, 'sha256:' + '0' * 64
LOCK = json.dumps({'components': {'honua-server': {'source': {'revision': 'a' * 40}, 'artifacts': [{'kind': 'image', 'digest': DIGEST}]}}}).encode()
CANDIDATE = promise.Candidate.from_lock(LOCK)
OWN_RUN = 9
WORKED = {'name': 'lock', 'conclusion': 'success', 'steps': [{'name': 'Set up job', 'conclusion': 'success'}]}


def driver_run(run_id: int, **changes) -> dict:
    return {'id': run_id, 'run_number': run_id, 'html_url': f'run-{run_id}', 'head_sha': f'commit-{run_id}', 'run_attempt': 1,
            'head_branch': 'trunk', 'status': 'completed', 'conclusion': 'failure', 'triggering_actor': {'login': 'someone'}, 'created_at': f'2026-12-{run_id:02}T00:00:00Z',
            'display_title': f'Release gates {CANDIDATE.id} image {DIGEST} source {CANDIDATE.server_sha} (with live AWS)'} | changes


def titled(run_id: int, title: str, **changes) -> dict:
    return driver_run(run_id, display_title=title, **changes)


OLDER = titled(7, 'Release gates (without live AWS)', created_at='2026-12-01T00:00:00Z')


@pytest.fixture
def github(monkeypatch):
    """Serve these driver runs, each attempt with the same jobs, and a verdict that names its run."""
    answers = {'runs': [], 'jobs': [WORKED], 'missing': 0}

    def get(url, token):
        if '/commits/' in url:
            return {'commit': {'committer': {'date': '2027-01-05T00:00:00Z'}}}
        if '/jobs?' in url:
            return {'jobs': answers['jobs'], 'total_count': len(answers['jobs'])}
        if '/attempts/' in url:
            return driver_run(2)
        if url.endswith(f'/runs/{OWN_RUN}'):
            return {'run_started_at': '2027-01-06T00:00:00Z'}
        return {'workflow_runs': answers['runs'], 'total_count': len(answers['runs']) + answers['missing']}

    monkeypatch.setattr(history.window, '_get', get)
    monkeypatch.setattr(history.window, '_promise_receipt', lambda source, run_id, token: {'verdict': run_id})
    return answers


def earlier() -> dict:
    return history.earlier_runs(CANDIDATE, (OWN_RUN, OWN_RUN), 'token')


def test_every_other_live_run_of_the_server_is_read_oldest_first(github):
    github['runs'] = [driver_run(OWN_RUN), titled(8, f'Release gates {OTHER_LOCK} image {DIGEST} (with live AWS)'), driver_run(7),
                      titled(6, f'Release gates {CANDIDATE.id} (without live AWS)'), driver_run(5, head_branch='feature'),
                      titled(4, f'Release gates {OTHER_LOCK} image {OTHER_LOCK} (with live AWS)'),
                      titled(10, f'Release gates {OTHER_LOCK} image {OTHER_LOCK} source {CANDIDATE.server_sha} (with live AWS)')]
    assert earlier() == {'notCounted': [], 'gaps': [], 'runs': [
        {'run': f'run-{number}', 'verdict': {'verdict': number}, 'started': ['lock'], 'actor': 'someone'} for number in (7, 8, 10)]}


def test_a_run_repeated_in_place_has_no_readable_verdict(github):
    github['runs'] = [OLDER, driver_run(8, run_attempt=2)]
    assert [run['verdict'] for run in earlier()['runs']] == [None]


def test_a_deleted_run_is_a_gap(github):
    unrelated = titled(5, 'Release gates (without live AWS)')
    for present, missing in (([driver_run(6), driver_run(8)], '7'), ([driver_run(6), driver_run(7)], '8'), ([], '6, 7, 8')):
        github['runs'] = [unrelated, *present]
        assert earlier()['gaps'] == [f'runs are missing on GitHub, so their results are unknown: numbers {missing}']


REFUSED = {'name': 'lock', 'conclusion': 'failure', 'steps': [
    {'name': 'Refuse a lock its source commit does not derive', 'conclusion': 'failure'}]}


@pytest.mark.parametrize(('jobs', 'reason'), [
    ([], 'cancelled before any step ran'), ([REFUSED, WORKED | {'name': 'verdict'}], 'its inputs were refused')])
def test_a_dispatch_that_never_began_is_listed_apart(github, jobs, reason):
    github.update(runs=[OLDER, driver_run(8, conclusion='cancelled')], jobs=jobs)
    assert earlier() == {'runs': [], 'gaps': [], 'notCounted': [{'run': 'run-8', 'actor': 'someone', 'reason': reason}]}


@pytest.fixture
def lock(tmp_path):
    path = tmp_path / 'platform-lock.json'
    path.write_bytes(LOCK)
    return path


def test_the_command_writes_what_it_read_or_what_it_could_not_read(github, lock, tmp_path, monkeypatch):
    out = tmp_path / 'earlier.json'
    command = ['earlier', '--platform-lock', str(lock), '--run-id', str(OWN_RUN), '--run-number', str(OWN_RUN), '--out', str(out)]
    monkeypatch.setenv('GH_TOKEN', 'token')
    github['runs'] = [OLDER, driver_run(8)]
    assert history.main(command) == 0
    written = json.loads(out.read_text())
    assert len(written['runs']) == 1 and written['sourceCommittedAt'] == '2027-01-05T00:00:00Z'
    assert written['runStartedAt'] == '2027-01-06T00:00:00Z'

    def refuse(url, token):
        raise HTTPError(url, 403, 'rate limit exceeded', None, None)
    monkeypatch.setattr(history.window, '_get', refuse)
    assert history.main(command) == 1
    [gap] = json.loads(out.read_text())['gaps']
    assert 'sourceCommittedAt' not in json.loads(out.read_text())
    assert '403: rate limit exceeded' in gap and f'/{history.DRIVER}/runs' in gap


@pytest.mark.parametrize(('others', 'attempt', 'code'), [
    ([driver_run(8)], 1, 0), ([driver_run(8, status='in_progress')], 1, 1), ([driver_run(8, status='queued')], 1, 1),
    ([driver_run(8, status='waiting', head_branch='feature')], 1, 1), ([driver_run(10, status='queued')], 1, 0),
    ([driver_run(10, status='in_progress')], 2, 1)],
    ids=['another run ended', 'one runs', 'one is queued', 'one waits for approval', 'a later one yields itself', 'a re-run yields'])
def test_a_dispatch_while_another_driver_run_is_active_is_refused(github, monkeypatch, others, attempt, code):
    monkeypatch.setenv('GH_TOKEN', 'token')
    listed = {run['id']: run for run in [driver_run(8), driver_run(OWN_RUN, status='in_progress', run_attempt=attempt), *others]}
    github['runs'] = list(listed.values())
    assert history.main(['alone', '--run-id', str(OWN_RUN)]) == code


def test_a_dispatch_is_refused_when_the_run_before_it_is_not_listed(github, monkeypatch):
    monkeypatch.setenv('GH_TOKEN', 'token')
    github['runs'] = [driver_run(7), driver_run(OWN_RUN, status='in_progress')]
    assert history.main(['alone', '--run-id', str(OWN_RUN)]) == 1
    github['runs'] = [driver_run(1, status='in_progress')]
    assert history.main(['alone', '--run-id', '1']) == 0


def test_a_run_that_github_does_not_list_yet_is_refused(github, monkeypatch):
    monkeypatch.setenv('GH_TOKEN', 'token')
    assert history.main(['alone', '--run-id', str(OWN_RUN)]) == 1


@pytest.mark.parametrize(('title', 'code'), [
    (f'Release gates {CANDIDATE.id} image {DIGEST} source {CANDIDATE.server_sha} (with live AWS)', 0),
    (f'Release gates {CANDIDATE.id} image {DIGEST} source {CANDIDATE.server_sha}', 1),
    (f'Release gates {CANDIDATE.id} image {DIGEST} (with live AWS)', 1), (f'Release gates {CANDIDATE.id} (with live AWS)', 1),
    (f'Release gates  image {DIGEST} (with live AWS)', 1), ('Release gates  image  (with live AWS)', 1)])
def test_a_run_that_later_runs_could_not_find_is_refused(lock, title, code):
    assert history.main(['named', '--platform-lock', str(lock), '--title', title]) == code
