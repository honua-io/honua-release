"""What a producer's runs say about a candidate is read whole, whatever the runs are called and whenever they ran."""
from __future__ import annotations

import pytest

from attempt_rule import OTHER as ELSE, SAME, UNKNOWN, Server
import producer_history as history
import release_promise_v2 as promise

IMAGE, OTHER_IMAGE, OTHER = ('sha256:' + digit * 64 for digit in 'def')
SOURCE, OTHER_SOURCE = 'a' * 40, 'b' * 40
CANDIDATE = promise.Candidate('sha256:' + 'c' * 64, {'serverDigest': IMAGE}, SOURCE)
PRODUCER = history.Producer('supply', 'honua-io/honua-release', 'gate-security.yml')
WORKED = {'name': 'report', 'conclusion': 'failure', 'steps': [{'name': 'Enforce', 'conclusion': 'failure'}]}


def run(number: int, title: str, **changes) -> dict:
    return {'id': number, 'run_number': number, 'run_attempt': 1, 'html_url': f'run-{number}', 'display_title': title,
            'conclusion': 'failure', 'status': 'completed', 'head_branch': 'trunk', 'created_at': '2026-10-02T00:00:00Z',
            'head_sha': f'commit-{number}'} | changes


class GitHub:
    """Serves runs by workflow file, and the same jobs for every attempt."""

    def __init__(self):
        self.runs = {'gate-security.yml': []}
        self.jobs = [WORKED]
        self.receipts = {}

    def read(self, url: str) -> dict:
        if '/commits/' in url:
            return {'commit': {'committer': {'date': '2026-11-01T00:00:00Z'}}}
        if '/jobs?' in url:
            return {'jobs': self.jobs, 'total_count': len(self.jobs)}
        runs = self.runs[url.split('/workflows/')[1].split('/')[0]]
        return {'workflow_runs': runs, 'total_count': len(runs)}


@pytest.fixture
def github(monkeypatch) -> GitHub:
    servers = {'commit-1': Server(IMAGE, SOURCE), 'commit-2': Server(OTHER_IMAGE, OTHER_SOURCE), 'commit-3': Server(OTHER_IMAGE, SOURCE)}
    monkeypatch.setattr(history, '_locked_at', lambda repository, commit: (OTHER, servers[commit]) if commit in servers else None)
    return GitHub()


def read(github: GitHub) -> dict:
    return history.history(PRODUCER, history.Reader(github.read, lambda producer, run_id: github.receipts.get(run_id)), CANDIDATE)


@pytest.mark.parametrize(('number', 'title', 'server'), [
    (9, f'gate {CANDIDATE.id}', SAME), (9, f'gate {CANDIDATE.id.upper()}', SAME), (9, f'gate {IMAGE}', SAME),
    (9, f'gate {SOURCE}', SAME), (1, f'gate {OTHER}', SAME), (3, f'gate {OTHER}', SAME), (2, f'gate {OTHER}', ELSE),
    (9, f'gate {OTHER}', UNKNOWN), (1, f'gate {"0" * 64}', UNKNOWN), (9, 'gate dev-local', None)],
    ids=['the candidate', 'in capitals', 'the image', 'the source commit', 'a lock with the image', 'a lock with a rebuild',
         'a lock with another server', 'a lock nobody can derive', 'a lock its commit does not derive', 'nothing'])
def test_the_server_of_a_run_is_what_its_title_leads_to(github, number, title, server):
    github.runs['gate-security.yml'] = [run(number, title)]
    [found] = read(github)['runs']
    assert found['server'] == server and ('attempts' in found) == (server in (SAME, UNKNOWN))


def test_the_image_a_receipt_observed_replaces_the_named_one(github):
    github.runs['gate-security.yml'] = [run(2, f'gate {OTHER}')]
    github.receipts[2] = {'observed': {'serverDigest': IMAGE}}
    assert read(github)['runs'][0]['server'] == SAME


@pytest.mark.parametrize(('event', 'commit', 'server'), [
    ('schedule', SOURCE, SAME), ('push', SOURCE, SAME), ('schedule', OTHER_SOURCE, ELSE), ('workflow_dispatch', SOURCE, None)])
def test_a_scheduled_run_of_the_servers_repository_tested_its_own_commit(github, event, commit, server):
    github.runs['gate-security.yml'] = [run(1, 'CITE Evidence Report', event=event, head_sha=commit,
                                            repository={'full_name': 'honua-io/honua-server'})]
    assert read(github)['runs'][0]['server'] == server
    github.runs['gate-security.yml'][0]['repository'] = {'full_name': 'honua-io/honua-release'}
    assert read(github)['runs'][0]['server'] is None


def test_a_run_that_passed_on_a_second_attempt_shows_its_first(github):
    github.runs['gate-security.yml'] = [run(1, f'gate {CANDIDATE.id}', conclusion='success')]
    assert [attempt['conclusion'] for attempt in read(github)['runs'][0]['attempts']] == ['success']
    github.runs['gate-security.yml'][0]['run_attempt'] = 2
    read_run = github.read
    github.read = lambda url: run(1, '') | {'html_url': 'run-1/attempts/1'} if url.endswith('/attempts/1') else read_run(url)
    assert [attempt['conclusion'] for attempt in read(github)['runs'][0]['attempts']] == ['failure', 'success']


@pytest.mark.parametrize(('created', 'missing'), [('2026-10-02T00:00:01Z', True), ('2026-10-01T23:59:59Z', False)])
def test_a_deleted_run_that_can_have_tested_the_source_is_a_gap_whatever_ran_after_it(github, created, missing):
    github.runs['gate-security.yml'] = [run(1, f'gate {OTHER}', created_at='2026-10-01T00:00:00Z'), run(3, 'gate dev-local', created_at=created),
                                        run(4, f'gate {CANDIDATE.id}', created_at='2026-12-01T00:00:00Z')]
    assert read(github)['gaps'] == (['runs are missing on GitHub, so their results are unknown: numbers 2'] if missing else [])


def test_the_pins_of_a_commit_derive_the_candidate_its_producers_name():
    repository = history.ReleaseRepository()
    head = repository.commit('HEAD')
    derived = history._locked_at(repository, head)
    assert derived and all(vars(derived[1]).values())
    assert history._locked_at(repository, '0' * 40) is None
