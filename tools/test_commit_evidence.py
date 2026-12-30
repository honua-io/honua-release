"""CI results count for a candidate only when they come from its own commit and nothing on it failed."""
from __future__ import annotations

import copy
import json

import pytest

from candidate_lock_file import GATE_PLAN, ROOT, canonical_bytes, sha256
import commit_evidence as evidence
import rc_gate_window as window

COMMIT, PREVIOUS_COMMIT = 'a' * 40, 'b' * 40
PREVIOUS_DIGEST = 'sha256:' + 'c' * 64
LOCK = {'components': {'honua-server': {'sourceRevision': COMMIT}},
        'previousRelease': {'tag': '2026.1-rc.3', 'serverRevision': PREVIOUS_COMMIT, 'serverDigest': PREVIOUS_DIGEST}}
JOB_NAMES = (
    'Server Tests (Core 1)', 'Server Tests (Server Features Admin Authorization Matrix)',
    'Server Tests (Security and Authorization 1)', 'Server Tests (STAC and API Governance 2)', 'Test Suite Summary',
    '.NET Foundation Tests (Server)', 'AOT Build Verification', 'Store image proofs / Measure postgis (aot, amd64)',
    'Store image proofs / Measure postgis (aot, arm64)', 'MCP Certification (rest)', 'MCP Certification (grpc-web)',
    'Protocol profiles', 'GeoParquet interop evidence / GeoParquet execution evidence',
    'GeoArrow interop fixture / Produce GeoArrow 0.2 fixture')
RECEIPT = {
    'schema': 'honua.previous-image-compatibility/v1', 'candidate': COMMIT, 'outcome': 'compatible', 'ready': True,
    'previous': {'image': f'ghcr.io/honua-io/honua-server@{PREVIOUS_DIGEST}', 'revision': PREVIOUS_COMMIT},
    'journal': ['Honua.Server.Migrations.300_A.sql'], 'journal_after': ['Honua.Server.Migrations.300_A.sql'],
    'smoke': {'count_before': 4, 'written': True, 'count_after': 5, 'read_back': 1},
}


def job(name: str, conclusion: str | None = 'success', attempt: int = 1) -> dict:
    return {'name': name, 'conclusion': conclusion, 'run_attempt': attempt, 'started_at': '2026-12-10T10:00:00Z',
            'steps': [{'name': 'Run MCP Certification Tests', 'conclusion': conclusion}]}


class Server:
    """honua-server's Actions API, holding one good full CI run and one good previous-image run on the commit."""

    def __init__(self):
        self.runs = {evidence.FULL_CI: [self.run(1, evidence.FULL_CI, display_title='CI full ')],
                     evidence.PR_GATE: [self.run(2, evidence.PR_GATE, display_title='PR Gate')]}
        skipped_placeholder = job('Server Tests (${{ matrix.shard_name }})', 'skipped')
        self.jobs = {1: [*map(job, JOB_NAMES), skipped_placeholder], 2: [job('PR Gate / Previous image compatibility')]}
        self.receipt = copy.deepcopy(RECEIPT)
        self.artifacts = []

    @staticmethod
    def run(run_id: int, workflow: str, **changes) -> dict:
        return {'id': run_id, 'status': 'completed', 'conclusion': 'success', 'head_sha': COMMIT, 'head_branch': 'trunk',
                'event': 'workflow_dispatch', 'path': f'.github/workflows/{workflow}', 'run_attempt': 1,
                'head_repository': {'full_name': evidence.SERVER}, 'created_at': '2026-12-10T10:00:00Z',
                'html_url': f'https://github.com/{evidence.SERVER}/actions/runs/{run_id}', **changes}

    def get(self, url: str, token: str) -> dict:
        if '/attempts/' in url:
            return {'conclusion': 'success'}
        if '/jobs?' in url:
            jobs = self.jobs[int(url.split('/runs/')[1].split('/')[0])]
            return {'jobs': jobs, 'total_count': len(jobs)}
        runs = self.runs[url.split('/workflows/')[1].split('/')[0]]
        return {'workflow_runs': runs, 'total_count': len(runs)}

    def read_receipt(self, source: window.ReceiptSource, run_id: int, token: str) -> object:
        self.artifacts.append((source.artifact, source.receipt, run_id))
        return self.receipt

    def statuses(self) -> dict:
        return {case['id']: case['status'] for case in evidence.collect(canonical_bytes(LOCK), 'token')['cases']}


@pytest.fixture
def server(monkeypatch) -> Server:
    fake = Server()
    monkeypatch.setattr(window, '_get', fake.get)
    monkeypatch.setattr(window, '_promise_receipt', fake.read_receipt)
    return fake


def test_results_name_the_candidate_and_cover_exactly_the_planned_cases(server):
    results = evidence.collect(canonical_bytes(LOCK), 'token')
    plan = json.loads((ROOT / GATE_PLAN).read_text(encoding='utf-8'))
    planned = {case['id'] for gate in plan['gates'] for case in gate['cases'] if case['producer'] == evidence.PRODUCER}
    assert results['candidateLockSha256'] == sha256(canonical_bytes(LOCK)) and results['producer'] == evidence.PRODUCER
    assert {case['id'] for case in results['cases']} == planned == set(server.statuses())
    assert {case['status'] for case in results['cases']} == {evidence.PASSED}
    assert server.artifacts[0] == ('pr-gate-previous-image-compat-1', 'receipt.json', 2)


@pytest.mark.parametrize('changes', [
    {'head_sha': 'd' * 40}, {'head_branch': 'fix/x'}, {'event': 'pull_request'}, {'path': '.github/workflows/x.yml'},
    {'head_repository': {'full_name': 'someone/honua-server'}}, {'display_title': 'CI affected '},
    {'display_title': 'CI routed '}, {'display_title': 'CI '}])
def test_a_green_run_that_is_not_a_full_trunk_run_of_the_commit_proves_nothing(server, changes):
    server.runs[evidence.FULL_CI][0].update(changes)
    assert {server.statuses()[case] for case in evidence.CI_CASES} == {evidence.NOT_RUN}


@pytest.mark.parametrize('conclusion', ['failure', 'cancelled', 'skipped', 'timed_out', 'neutral', None])
@pytest.mark.parametrize('case', evidence.CI_CASES)
def test_one_job_that_did_not_succeed_fails_its_case(server, case, conclusion):
    name = next(item for item in JOB_NAMES if evidence.re.fullmatch(evidence.CI_CASES[case][0], item))
    server.jobs[1].append(job(name, conclusion))
    assert server.statuses()[case] == evidence.FAILED


@pytest.mark.parametrize('name', JOB_NAMES[1:])
def test_a_job_that_is_gone_fails_a_case_instead_of_leaving_it(server, name):
    server.jobs[1] = [item for item in server.jobs[1] if item['name'] != name]
    assert evidence.FAILED in server.statuses().values()


def test_a_later_pass_does_not_hide_an_earlier_failure_on_the_commit(server):
    server.runs[evidence.FULL_CI].insert(0, Server.run(3, evidence.FULL_CI, display_title='CI full ', conclusion='failure'))
    server.jobs[3] = [*map(job, JOB_NAMES[1:]), job(JOB_NAMES[0], 'failure')]
    statuses = server.statuses()
    assert statuses['server-test-shards'] == evidence.FAILED and statuses['aot-build'] == evidence.PASSED


def test_a_run_replaced_before_it_started_or_still_running_fails(server):
    server.runs[evidence.FULL_CI].append(Server.run(3, evidence.FULL_CI, display_title='CI full ', conclusion='cancelled'))
    server.jobs[3] = []
    assert {server.statuses()[case] for case in evidence.CI_CASES} == {evidence.FAILED}
    server.runs[evidence.FULL_CI][1].update(status='in_progress', conclusion=None)
    server.jobs[3] = list(server.jobs[1])
    assert {server.statuses()[case] for case in evidence.CI_CASES} == {evidence.FAILED}


def test_every_result_of_a_run_names_the_commit_that_the_run_tested(server):
    assert {str(case.get('tested')) for case in evidence.collect(canonical_bytes(LOCK), 'token')['cases']} == {str({'sourceCommit': COMMIT})}


def test_a_rerun_does_not_hide_that_the_first_attempt_never_ran_the_job(server):
    server.runs[evidence.FULL_CI][0]['run_attempt'] = 2
    server.jobs[1] = [job('.NET Foundation Tests (Server)', 'failure'), job('Server Tests (${{ matrix.shard_name }})', 'skipped'),
                      *(job(name, attempt=2) for name in JOB_NAMES)]
    assert {server.statuses()[case] for case in evidence.CI_CASES} == {evidence.FAILED}


@pytest.mark.parametrize('steps', [[], [{'name': 'Report skipped certification', 'conclusion': 'success'}],
                                   [{'name': 'Run MCP Certification Tests', 'conclusion': 'skipped'}]])
def test_a_green_certification_job_that_tested_nothing_fails(server, steps):
    next(item for item in server.jobs[1] if item['name'] == 'MCP Certification (rest)')['steps'] = steps
    assert server.statuses()['format-and-protocol-conformance'] == evidence.FAILED


def test_a_receipt_is_read_from_the_attempt_that_ran_the_check_and_not_from_one_that_kept_it(server):
    server.runs[evidence.PR_GATE][0]['run_attempt'] = 2
    server.jobs[2].append(job('PR Gate / Previous image compatibility', attempt=2))
    assert server.statuses()[evidence.PREVIOUS_IMAGE_CASE] == evidence.PASSED
    assert [artifact for artifact, _, _ in server.artifacts] == ['pr-gate-previous-image-compat-1']
    server.jobs[2][1]['started_at'] = '2026-12-10T12:00:00Z'
    server.artifacts.clear()
    assert server.statuses()[evidence.PREVIOUS_IMAGE_CASE] == evidence.PASSED
    assert [artifact[-1] for artifact, _, _ in server.artifacts] == ['1', '2']


def test_a_job_listing_that_is_not_whole_is_an_error(server, monkeypatch, tmp_path):
    lock, out = tmp_path / 'lock.json', tmp_path / 'out.json'
    lock.write_bytes(canonical_bytes(LOCK))
    monkeypatch.setenv('GH_TOKEN', 'token')
    assert evidence.main(['--lock', str(lock), '--out', str(out)]) == 0
    out.unlink()
    monkeypatch.setattr(window, '_get', lambda url, token: {**server.get(url, token), 'total_count': 999})
    assert evidence.main(['--lock', str(lock), '--out', str(out)]) == 1 and not out.exists()


RECEIPT_SPOILERS = {
    'an expected refusal': lambda r: r.update(outcome='incompatible', ready=False),
    'a verdict without measurements': lambda r: r.pop('smoke'),
    'no schema': lambda r: r.pop('schema'),
    'another candidate': lambda r: r.update(candidate='d' * 40),
    'the nightly image': lambda r: r['previous'].update(image='ghcr.io/honua-io/honua-server:nightly-aot'),
    'another image': lambda r: r['previous'].update(image='ghcr.io/honua-io/honua-server@sha256:' + 'd' * 64),
    'an image of another commit': lambda r: r['previous'].update(revision='d' * 40),
    'never ready': lambda r: r.update(ready=False),
    'an empty layer': lambda r: r['smoke'].update(count_before=0, count_after=1),
    'a boolean for a count': lambda r: r['smoke'].update(read_back=True),
    'a refused write': lambda r: r['smoke'].update(written=False),
    'a lost write': lambda r: r['smoke'].update(count_after=4),
    'no migrations': lambda r: r.update(journal=[], journal_after=[]),
    'a changed journal': lambda r: r.update(journal_after=['Honua.Server.Migrations.299_B.sql']),
}


@pytest.mark.parametrize('spoil', RECEIPT_SPOILERS.values(), ids=RECEIPT_SPOILERS.keys())
def test_a_receipt_that_does_not_show_the_previous_release_working_fails(server, spoil):
    spoil(server.receipt)
    assert server.statuses()[evidence.PREVIOUS_IMAGE_CASE] == evidence.FAILED


@pytest.mark.parametrize('receipt', [None, [], 'compatible'])
def test_a_green_job_without_a_readable_receipt_fails(server, receipt):
    server.receipt = receipt
    assert server.statuses()[evidence.PREVIOUS_IMAGE_CASE] == evidence.FAILED


@pytest.mark.parametrize('conclusion', ['success', 'failure'])
def test_a_candidate_without_a_previous_release_reports_that_and_no_pass(server, conclusion):
    server.jobs[2] = [job('PR Gate / Previous image compatibility', conclusion)]
    results = evidence.collect(canonical_bytes(LOCK | {'previousRelease': None}), 'token')
    case = next(case for case in results['cases'] if case['id'] == evidence.PREVIOUS_IMAGE_CASE)
    assert (case['status'], case['evidence']) == ('no-earlier-release', None)
    assert 'no earlier release' in case['detail'] and not server.artifacts


def test_the_previous_image_case_needs_its_own_job_to_have_run_and_passed(server):
    server.jobs[2] = [job('PR Gate / Previous image compatibility', 'failure'), *server.jobs[2]]
    assert server.statuses()[evidence.PREVIOUS_IMAGE_CASE] == evidence.FAILED
    server.jobs[2] = [job('PR Gate')]
    assert server.statuses()[evidence.PREVIOUS_IMAGE_CASE] == evidence.NOT_RUN


def test_a_pass_is_dated_by_the_first_of_its_jobs(server):
    server.jobs[1][0]['started_at'] = '2026-12-09T08:00:00Z'
    cases = {case['id']: case for case in evidence.collect(canonical_bytes(LOCK), 'token')['cases']}
    assert cases['server-test-shards']['observedAt'] == '2026-12-09T08:00:00Z'
    assert cases['aot-build']['observedAt'] == cases[evidence.PREVIOUS_IMAGE_CASE]['observedAt'] == '2026-12-10T10:00:00Z'
