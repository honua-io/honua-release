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
            'conclusion': 'failure', 'status': 'completed', 'head_branch': 'trunk', 'head_sha': f'commit-{number}'} | changes


class GitHub:
    """Serves runs by workflow file, and the same jobs for every attempt."""

    def __init__(self):
        self.runs = {'gate-security.yml': [], 'release-train.yml': []}
        self.jobs = [WORKED]
        self.receipts = {}

    def read(self, url: str) -> dict:
        if '/jobs?' in url:
            return {'jobs': self.jobs, 'total_count': len(self.jobs)}
        runs = self.runs[url.split('/workflows/')[1].split('/')[0]]
        return {'workflow_runs': runs, 'total_count': len(runs)}


@pytest.fixture
def github(monkeypatch) -> GitHub:
    servers = {'commit-1': Server(IMAGE, SOURCE), 'commit-2': Server(OTHER_IMAGE, OTHER_SOURCE), 'commit-3': Server(OTHER_IMAGE, SOURCE)}
    monkeypatch.setattr(history, '_locked_at', lambda repository, commit: (OTHER, servers[commit]) if commit in servers else None)
    monkeypatch.setattr(history, '_pinned_server', lambda repository, commit: servers[commit])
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


def test_a_run_that_passed_on_a_second_attempt_shows_its_first(github):
    github.runs['gate-security.yml'] = [run(1, f'gate {CANDIDATE.id}', conclusion='success')]
    assert [attempt['conclusion'] for attempt in read(github)['runs'][0]['attempts']] == ['success']
    github.runs['gate-security.yml'][0]['run_attempt'] = 2
    read_run = github.read
    github.read = lambda url: run(1, '') | {'html_url': 'run-1/attempts/1'} if url.endswith('/attempts/1') else read_run(url)
    assert [attempt['conclusion'] for attempt in read(github)['runs'][0]['attempts']] == ['failure', 'success']


def test_a_deleted_run_after_the_first_of_the_image_is_a_gap(github):
    github.runs['gate-security.yml'] = [run(1, f'gate {OTHER}'), run(3, f'gate {CANDIDATE.id}')]
    assert read(github)['gaps'] == ['runs are missing on GitHub, so their results are unknown: numbers 2']


def test_a_train_that_failed_this_gate_on_the_image_is_read(github):
    github.runs['release-train.yml'] = [run(number, 'release-train 2026.1') for number in (1, 2, 3)]
    github.jobs = [WORKED | {'name': 'gate_security / report'}]
    assert [found['html_url'] for found in read(github)['runs']] == ['run-1', 'run-3']
    github.jobs = [WORKED | {'name': 'gate_contract / report'}]
    assert read(github)['runs'] == []


def test_a_failed_train_whose_pins_nobody_can_read_counts(github, monkeypatch):
    monkeypatch.setattr(history, '_pinned_server', lambda repository, commit: Server())
    github.runs['release-train.yml'] = [run(1, 'release-train 2026.1')]
    github.jobs = [WORKED | {'name': 'gate_security / report'}]
    assert [found['server'] for found in read(github)['runs']] == [UNKNOWN]


def test_a_train_whose_gate_did_not_start_its_report_failed_it(github):
    github.runs['release-train.yml'] = [run(1, 'release-train 2026.1')]
    report = {'name': 'gate_security / report', 'conclusion': 'failure', 'steps': []}
    scan = WORKED | {'name': 'gate_security / scan', 'conclusion': 'success'}
    github.jobs = [scan, report, WORKED | {'name': 'publish'}]
    [found] = read(github)['runs']
    assert found['attempts'][0]['fault'] is None and found['attempts'][0]['neverBegan'] is None
    github.jobs = [report, WORKED | {'name': 'publish'}]
    assert read(github)['runs'][0]['attempts'][0]['fault'] == 'GitHub ran no step of any job and failed gate_security / report'


def test_every_gate_the_train_calls_is_known_by_its_job():
    called = {row['id']: [history._called_as(name) for name in row['producer'].get('workflows', [])]
              for row in promise.load_contract()['rows'] if row['id'] in ('supply', 'sdk-contract', 'aot-soak')}
    assert called == {'sdk-contract': ['gate_contract', 'gate_contract_live'], 'supply': ['gate_sbom', 'gate_security'],
                      'aot-soak': [None]}


def test_the_pins_of_a_commit_derive_the_candidate_its_producers_name():
    repository = history.ReleaseRepository()
    head = repository.commit('HEAD')
    derived = history._locked_at(repository, head)
    assert derived and derived[1] == history._pinned_server(repository, head) and all(vars(derived[1]).values())
    assert history._locked_at(repository, '0' * 40) is None and history._pinned_server(repository, '0' * 40) == Server()
