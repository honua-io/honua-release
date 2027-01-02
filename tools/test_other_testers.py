"""A failure of the server that no gate run recorded still reaches the verdict of the row it belongs to."""
from __future__ import annotations

import base64
import copy
import datetime as dt
import json
import urllib.error

import pytest

from candidate_lock_file import ReleaseRepository
import other_testers as others
import producer_history
from producer_history import server_of
import rc_gate_window as window
import release_promise_v2 as promise
from release_promise_checks import unlisted_testers
import tester_scan
import workflow_artifacts as artifacts
from attempt_rule import OTHER, SAME, UNKNOWN, Server, compared
from test_release_promise_v2 import CANDIDATE, CONTRACT, ROWS, SERVER_DIGEST, receipt

SOURCE, OTHER_SOURCE, OTHER_DIGEST = CANDIDATE.server_sha, 'b' * 40, 'sha256:' + 'e' * 64
NOW = dt.datetime(2026, 12, 10, 12, tzinfo=dt.timezone.utc)
SOAK, PARITY = 'Memory-capped Native AOT soak (arm64, 1 GiB, swap disabled)', 'AOT runtime parity (amd64)'
PROOF = 'rc2-rigor-producers.yml'
NAMED = f'RC2 rigor proof image {SERVER_DIGEST} source {SOURCE} candidate {CANDIDATE.id}'


def job(name: str, conclusion: str) -> dict:
    return {'name': name, 'conclusion': conclusion, 'steps': [{'name': 'Run', 'conclusion': conclusion}]}


def run(run_id: int, title: str, **changes) -> dict:
    return {'id': run_id, 'run_number': run_id, 'run_attempt': 1, 'html_url': f'https://github.com/run/{run_id}',
            'display_title': title, 'conclusion': 'failure', 'status': 'completed', 'event': 'workflow_dispatch',
            'head_branch': 'trunk', 'head_sha': 'f' * 40, 'created_at': f'2026-12-10T0{run_id}:00:00Z',
            'run_started_at': f'2026-12-10T0{run_id}:00:00Z', 'updated_at': f'2026-12-10T0{run_id}:59:00Z'} | changes


class GitHub:
    """Serves runs by workflow file and jobs by run, and a source commit of 10 December, 00:30."""

    def __init__(self):
        self.runs, self.jobs, self.pins = {}, {}, {}

    def read(self, url: str, token: str = '') -> dict:
        if '/commits/' in url:
            return {'commit': {'committer': {'date': '2026-12-10T00:30:00Z'}}}
        if '/contents/' in url:
            return {'content': base64.b64encode(json.dumps(self.pins).encode()).decode()}
        if '/jobs?' in url:
            jobs = self.jobs[int(url.split('/runs/')[1].split('/')[0])]
            return {'jobs': jobs, 'total_count': len(jobs)}
        runs = self.runs.get(url.split('/workflows/')[1].split('/')[0], [])
        return {'workflow_runs': runs, 'total_count': len(runs)}


@pytest.fixture
def github(monkeypatch) -> GitHub:
    found = GitHub()
    monkeypatch.setattr(window, '_get', found.read)
    monkeypatch.setattr(others, '_pinned_server', lambda repository, commit: Server(SERVER_DIGEST, SOURCE))
    return found


def verdict(github: GitHub, monkeypatch, row_id: str) -> dict:
    """The row, when every one of its producer workflows passed after everything else."""
    row = copy.deepcopy(ROWS[row_id])
    for workflow in row['producer']['workflows']:
        github.runs[workflow] = [run(9, f'gate {CANDIDATE.id}', conclusion='success', run_number=1, path=f'.github/workflows/{workflow}',
                                     head_repository={'full_name': row['producer']['repo']})]
    monkeypatch.setattr(window, '_promise_receipt', lambda source, run_id, token: receipt(row_id, observedAt='2026-12-10T09:30:00Z'))
    admission = promise.Admission(CANDIDATE, NOW, dt.timedelta(days=7), blocking_limits=())
    return promise.evaluate_row(row, window._row_runs(row, 'token', admission), admission)


def is_red_for(result: dict, run_id: int) -> bool:
    return result['status'] == 'FAIL' and f'https://github.com/run/{run_id}' in result['reason']


def test_every_row_passes_when_no_other_workflow_failed(github, monkeypatch):
    rows = [row for row in CONTRACT['rows'] if row['producer'].get('alsoTestedBy') and row['producer']['state'] == 'built']
    assert {row['id'] for row in rows} == {'cite', 'aot-regression', 'aot-soak', 'sdk-contract', 'supply'}
    assert {verdict(github, monkeypatch, row['id'])['status'] for row in rows} == {'PASS'}


def test_a_failed_proof_is_named_before_any_gate_run_exists(github, monkeypatch):
    monkeypatch.setattr(window, '_promise_receipt', lambda source, run_id, token: None)
    github.runs[PROOF], github.jobs[1] = [run(1, 'RC2 Rigor Proof Producers')], [job(SOAK, 'failure')]
    admission = promise.Admission(CANDIDATE, NOW, dt.timedelta(days=7), blocking_limits=())
    row = ROWS['aot-soak']
    result = promise.evaluate_row(row, window._row_runs(row, 'token', admission), admission)
    assert is_red_for(result, 1) and 'no run names this candidate' in result['reason']


def test_a_failed_proof_that_started_no_gate_run_fails_both_rows(github, monkeypatch):
    skipped = {'name': 'Emit RC2 multi-arch AOT proof', 'conclusion': 'skipped', 'steps': []}
    github.runs[PROOF] = [run(1, NAMED), run(2, NAMED, conclusion='success')]
    github.jobs[1] = [job(SOAK, 'failure'), job(PARITY, 'failure'), job('AOT runtime parity (arm64)', 'failure'), skipped]
    for row_id in ('aot-soak', 'aot-regression'):
        assert is_red_for(verdict(github, monkeypatch, row_id), 1)


@pytest.mark.parametrize(('failed', 'passed', 'red'), [(SOAK, PARITY, 'aot-soak'), (PARITY, SOAK, 'aot-regression')])
def test_a_failed_proof_fails_only_the_row_it_answers_for(github, monkeypatch, failed, passed, red):
    github.runs[PROOF] = [run(1, NAMED)]
    github.jobs[1] = [job(failed, 'failure'), job(passed, 'success')]
    rows = {row_id: verdict(github, monkeypatch, row_id) for row_id in ('aot-soak', 'aot-regression')}
    assert is_red_for(rows.pop(red), 1) and [row['status'] for row in rows.values()] == ['PASS']


@pytest.mark.parametrize(('title', 'started', 'status'), [
    (f'proof image {OTHER_DIGEST} source {SOURCE}', '2026-12-10T01:00:00Z', 'FAIL'),
    (f'proof image {OTHER_DIGEST} source {OTHER_SOURCE}', '2026-12-10T01:00:00Z', 'PASS'),
    ('RC2 Rigor Proof Producers', '2026-12-10T01:00:00Z', 'FAIL'), ('RC2 Rigor Proof Producers', '2026-12-10T00:29:00Z', 'PASS'),
    (NAMED, '2026-12-10T00:29:00Z', 'FAIL')],
    ids=['a rebuild', 'another server', 'no name', 'no name, older than the source', 'named, whatever the clocks say'])
def test_a_failed_proof_follows_the_server_it_tested(github, monkeypatch, title, started, status):
    github.runs[PROOF] = [run(1, title, created_at=started, run_started_at=started)]
    github.jobs[1] = [job(SOAK, 'failure')]
    result = verdict(github, monkeypatch, 'aot-soak')
    assert result['status'] == status and is_red_for(result, 1) == (status == 'FAIL')


def test_a_failed_attempt_that_was_repeated_in_place_stays(github, monkeypatch):
    github.runs[PROOF] = [run(1, NAMED, run_attempt=2, conclusion='success')]
    read = github.read
    ended = {'1': 'failure', '2': 'success'}

    def by_attempt(url, token=''):
        if '/attempts/' not in url:
            return read(url)
        attempt = url.split('/attempts/')[1][0]
        return {'jobs': [job(SOAK, ended[attempt])], 'total_count': 1} if '/jobs?' in url else run(1, NAMED)
    monkeypatch.setattr(window, '_get', by_attempt)
    assert is_red_for(verdict(github, monkeypatch, 'aot-soak'), 1)
    ended['1'] = 'success'
    assert verdict(github, monkeypatch, 'aot-soak')['status'] == 'PASS'


def test_a_deleted_proof_is_red(github, monkeypatch):
    github.runs[PROOF] = [run(1, NAMED, conclusion='success'), run(3, NAMED, conclusion='success')]
    assert f'{PROOF}: runs are missing on GitHub' in verdict(github, monkeypatch, 'aot-soak')['reason']


@pytest.mark.parametrize(('source', 'status'), [(SOURCE, 'FAIL'), (OTHER_SOURCE, 'PASS'), ('', 'FAIL')],
                         ids=['this server', 'another server', 'no server named'])
def test_a_gate_that_failed_inside_a_nightly_fails_its_row(github, monkeypatch, source, status):
    github.runs['nightly-certification.yml'] = [run(1, 'nightly-certification')]
    github.jobs[1] = [job(f'Candidate server ghcr.io/x@{OTHER_DIGEST} source {source}', 'success'),
                      job('train / gate_security / report', 'failure')]
    result = verdict(github, monkeypatch, 'supply')
    assert result['status'] == status and is_red_for(result, 1) == (status == 'FAIL')


def test_a_nightly_that_never_reached_the_gate_says_nothing(github, monkeypatch):
    github.runs['nightly-certification.yml'] = [run(1, 'nightly-certification')]
    github.jobs[1] = [job('resolve', 'failure'), {'name': 'train', 'conclusion': 'skipped', 'steps': []}]
    assert verdict(github, monkeypatch, 'supply')['status'] == 'PASS'


@pytest.mark.parametrize(('report', 'scan', 'status'), [('failure', 'success', 'FAIL'), ('success', 'success', 'PASS')])
def test_a_gate_that_failed_in_a_release_train_fails_its_row_even_without_a_report(github, monkeypatch, report, scan, status):
    github.runs['release-train.yml'] = [run(1, 'release-train 2026.1')]
    unstarted = {'name': 'gate_security / report', 'conclusion': report, 'steps': []}
    github.jobs[1] = [job('gate_security / scan', scan), unstarted, job('gate_securityish / report', 'failure')]
    result = verdict(github, monkeypatch, 'supply')
    assert result['status'] == status and is_red_for(result, 1) == (status == 'FAIL')


def test_a_cite_suite_that_failed_in_the_release_bundle_fails_the_row(github, monkeypatch):
    github.runs['release-bundle.yml'] = [run(1, f'Release bundle source {SOURCE}'), run(2, 'a pull request', head_branch='feature', event='pull_request')]
    github.jobs[1] = [job('Qualify OGC release candidate / cite-wfs20-conformance / run', 'failure')]
    assert is_red_for(verdict(github, monkeypatch, 'cite'), 1)


@pytest.mark.parametrize(('event', 'commit', 'status'), [
    ('schedule', SOURCE, 'FAIL'), ('schedule', OTHER_SOURCE, 'PASS'), ('workflow_dispatch', OTHER_SOURCE, 'FAIL')])
def test_a_cite_suite_that_failed_on_its_own_fails_the_row(github, monkeypatch, event, commit, status):
    github.runs['edr10-cite-nightly.yml'] = [run(1, 'EDR 1.0 CITE', event=event, head_sha=commit,
                                                 repository={'full_name': 'honua-io/honua-server'})]
    github.jobs[1] = [job('cite / run', 'failure')]
    result = verdict(github, monkeypatch, 'cite')
    assert result['status'] == status and is_red_for(result, 1) == (status == 'FAIL')


@pytest.mark.parametrize(('repository', 'commit', 'status'), [
    ('honua-io/honua-server', SOURCE, 'FAIL'), ('honua-io/honua-server', OTHER_SOURCE, 'PASS')])
def test_a_certification_that_the_nightly_ran_on_the_tag_of_its_commit_counts(github, monkeypatch, repository, commit, status):
    github.runs['cite-certification.yml'] = [run(1, 'CITE Certification [nightly-certification-7-1]', head_sha=commit,
                                                 head_branch=f'nightly-candidate/{commit}', repository={'full_name': repository})]
    github.jobs[1] = [job('cite / Build CITE Evidence Bundle', 'failure')]
    result = verdict(github, monkeypatch, 'cite')
    assert result['status'] == status and is_red_for(result, 1) == (status == 'FAIL')


def test_an_sdk_certification_that_the_nightly_ran_counts_although_its_tag_is_a_commit_of_the_sdk(github, monkeypatch):
    github.runs['sdk-certification.yml'] = [run(1, 'SDK [nightly-certification-7-1]', head_branch=f'nightly-candidate/{OTHER_SOURCE}',
                                                repository={'full_name': 'honua-io/honua-sdk-dotnet'})]
    github.jobs[1] = [job('certify', 'failure')]
    assert is_red_for(verdict(github, monkeypatch, 'sdk-contract'), 1)


@pytest.mark.parametrize(('pins', 'status'), [
    ({'serverSourceSha': SOURCE}, 'FAIL'), ({'serverImage': f'ghcr.io/x@{SERVER_DIGEST}'}, 'FAIL'), ({'serverSourceSha': OTHER_SOURCE}, 'PASS')])
def test_a_scheduled_sdk_run_tested_the_server_its_repository_pins(github, monkeypatch, pins, status):
    github.runs['sdk-certification.yml'] = [run(1, 'SDK', event='schedule', repository={'full_name': 'honua-io/honua-sdk-dotnet'})]
    github.jobs[1], github.pins = [job('certify', 'failure')], pins
    result = verdict(github, monkeypatch, 'sdk-contract')
    assert result['status'] == status and is_red_for(result, 1) == (status == 'FAIL')


@pytest.mark.parametrize('code', [404, 403])
def test_a_scheduled_sdk_run_from_before_its_repository_pinned_a_server_counts(github, code):
    def refuse(url):
        raise urllib.error.HTTPError(url, code, 'refused', None, None)
    tester = others.Tester(producer_history.Producer('sdk-contract', 'honua-io/honua-sdk-dotnet', 'sdk-certification.yml'), server_pins='pins.json')
    reader = producer_history.Reader(refuse, lambda *_: None)
    if code == 404:
        assert others._names_pinned(tester, {'head_sha': OTHER_SOURCE}, CANDIDATE, reader) == UNKNOWN
        return
    with pytest.raises(urllib.error.HTTPError):
        others._names_pinned(tester, {'head_sha': OTHER_SOURCE}, CANDIDATE, reader)


@pytest.mark.parametrize(('workflow', 'repository', 'work'), [
    ('conformance.yml', 'honua-io/honua-sdk-js', 'Scenarios'), ('sdk-conformance.yml', 'honua-io/honua-sdk-dotnet', 'Shared SDK Scenarios')])
@pytest.mark.parametrize(('changes', 'status'), [
    ({}, 'FAIL'), ({'display_title': f'SDK conformance source {OTHER_SOURCE}'}, 'PASS'), ({'event': 'pull_request'}, 'PASS'),
    ({'run_started_at': '2026-12-01T00:00:00Z'}, 'PASS')], ids=['no server', 'another server', 'a pull request', 'before the source'])
def test_a_dispatch_on_a_release_tag_that_names_no_server_counts(github, monkeypatch, workflow, repository, work, changes, status):
    assert (repository, workflow) in tester_scan.named_workflows(promise.load_contract())
    github.runs[workflow] = [run(1, 'SDK conformance (candidate)', head_branch='v3.1.0', repository={'full_name': repository}) | changes]
    github.jobs[1] = [job(work, 'failure')]
    result = verdict(github, monkeypatch, 'sdk-contract')
    assert result['status'] == status and is_red_for(result, 1) == (status == 'FAIL')


CONFORMANCE = 'uses: honua-io/honua-server/.github/actions/sdk-conformance@' + '9' * 40
CONFORMANCE_PINS = '.github/workflows/sdk-conformance.yml'


@pytest.mark.parametrize(('workflow', 'locked', 'compares'), [
    (CONFORMANCE, SOURCE, SAME), (CONFORMANCE, SERVER_DIGEST, SAME), (CONFORMANCE, OTHER_SOURCE, OTHER), (CONFORMANCE, None, UNKNOWN),
    ('run: scripts/start.sh', SOURCE, UNKNOWN)],
    ids=['its source', 'its image', 'another server', 'no lock yet', 'no conformance action'])
def test_a_pushed_run_tested_the_server_that_its_conformance_action_locks(workflow, locked, compares):
    def read(url):
        text = workflow if url.endswith(f'/honua-sdk-dotnet/contents/{CONFORMANCE_PINS}?ref={OTHER_SOURCE}') else locked
        if text is None:
            raise urllib.error.HTTPError(url, 404, 'Not Found', None, None)
        assert text is workflow or url.endswith(f'/honua-server/contents/{others.CONFORMANCE_LOCK}?ref={"9" * 40}')
        return {'content': base64.b64encode(text.encode()).decode()}
    tester = others.Tester(producer_history.Producer('sdk-contract', 'honua-io/honua-sdk-dotnet', 'sdk-conformance.yml'), server_pins=CONFORMANCE_PINS)
    reader = producer_history.Reader(read, lambda *_: None)
    assert others._names_pinned(tester, {'head_sha': OTHER_SOURCE}, CANDIDATE, reader) == compares


def test_a_failed_scan_of_published_releases_says_nothing_about_the_candidate(github, monkeypatch):
    github.runs['sbom-cve-monitor.yml'] = [run(1, 'SBOM', event='schedule', head_sha=SOURCE, repository={'full_name': 'honua-io/honua-server'})]
    github.jobs[1] = [job('Shipped SBOM CVE Scan (1.0)', 'failure')]
    assert verdict(github, monkeypatch, 'supply')['status'] == 'PASS'


@pytest.mark.parametrize(('soak', 'status'), [('failure', 'FAIL'), (None, 'PASS'), ('success', 'PASS')])
def test_a_proof_that_still_runs_fails_the_row_once_its_job_failed_and_is_listed_until_then(github, monkeypatch, soak, status):
    github.runs[PROOF] = [run(1, NAMED, status='in_progress', conclusion=None)]
    github.jobs[1] = [job(SOAK, soak), job(PARITY, None)]
    result = verdict(github, monkeypatch, 'aot-soak')
    assert result['status'] == status and is_red_for(result, 1) == (status == 'FAIL')
    assert [item['reason'] for item in result['notCounted']] == ([] if status == 'FAIL' else ['it is still running'])


def test_a_deleted_proof_is_red_although_no_other_proof_of_the_server_exists(github, monkeypatch):
    other = f'proof source {OTHER_SOURCE}'
    github.runs[PROOF] = [run(1, other, conclusion='success'), run(3, other, conclusion='success')]
    assert f'{PROOF}: runs are missing on GitHub, so their results are unknown: numbers 2' in verdict(github, monkeypatch, 'aot-soak')['reason']


def nightly_run_again(github: GitHub, first: str, second: str) -> None:
    """A nightly from before the source commit that was run again after it, with the server each attempt names."""
    github.runs[others.NIGHTLY] = [run(1, 'nightly-certification', created_at='2026-12-09T20:00:00Z', run_attempt=2)]
    read, sources = github.read, {'1': first, '2': second}

    def by_attempt(url, token=''):
        if '/attempts/' not in url:
            return read(url)
        source = sources[url.split('/attempts/')[1][0]]
        jobs = [job(f'Candidate server image source {source}', 'success'), job('train / gate_security / report', 'failure')]
        return {'jobs': jobs, 'total_count': 2} if '/jobs?' in url else run(1, 'nightly-certification')
    github.read = by_attempt


@pytest.mark.parametrize(('first', 'second', 'status'), [
    (OTHER_SOURCE, SOURCE, 'FAIL'), (SOURCE, OTHER_SOURCE, 'FAIL'), (OTHER_SOURCE, OTHER_SOURCE, 'PASS')])
def test_an_old_nightly_that_was_run_again_counts_for_every_server_it_tested(github, monkeypatch, first, second, status):
    nightly_run_again(github, first, second)
    monkeypatch.setattr(window, '_get', github.read)
    result = verdict(github, monkeypatch, 'supply')
    assert result['status'] == status and is_red_for(result, 1) == (status == 'FAIL')


def test_reading_goes_back_as_far_as_a_run_can_be_run_again(github):
    assert producer_history.history_start(github.read, SOURCE) == '2026-11-10T00:30:00Z'
    assert producer_history.history_start(github.read, None) == ''


@pytest.mark.parametrize(('repository', 'workflow', 'scan'), [
    ('honua-io/honua-release', 'release-bundle.yml', 'Build or reuse one immutable candidate'),
    ('honua-io/honua-server', 'security-nightly.yml', 'Container Security Scan (full)'),
    ('honua-io/honua-server', 'security-nightly.yml', 'Scan existing immutable image')])
def test_a_failed_image_scan_outside_the_gate_fails_the_supply_row(github, monkeypatch, repository, workflow, scan):
    github.runs[workflow] = [run(1, NAMED, repository={'full_name': repository})]
    github.jobs[1] = [job(scan, 'failure')]
    assert is_red_for(verdict(github, monkeypatch, 'supply'), 1)
    github.jobs[1] = [job('another job', 'failure')]
    assert verdict(github, monkeypatch, 'supply')['status'] == 'PASS'


def test_the_server_of_a_train_is_what_its_commit_pins():
    repository = ReleaseRepository()
    pinned = others._pinned_server(repository, repository.commit('HEAD'))
    assert pinned.digest and pinned.source and others._pinned_server(repository, '0' * 40) == Server()


def test_a_name_states_its_server_by_digest_candidate_or_source():
    texts = (SERVER_DIGEST, CANDIDATE.id, f'source {SOURCE}', f'source {OTHER_SOURCE}', OTHER_DIGEST, SOURCE, '')
    assert [compared(server_of(CANDIDATE), others.server_in(text, CANDIDATE)) for text in texts] == [SAME, SAME, SAME, OTHER, UNKNOWN, UNKNOWN, UNKNOWN]


def test_every_workflow_that_runs_a_gate_is_listed():
    assert unlisted_testers(CONTRACT) == []
    contract = copy.deepcopy(CONTRACT)
    supply = next(row for row in contract['rows'] if row['id'] == 'supply')
    listed = supply['producer']['alsoTestedBy']['gate-security.yml']
    listed.remove(next(item for item in listed if item['workflow'] == others.NIGHTLY))
    [problem] = unlisted_testers(contract)
    assert "nightly-certification.yml runs gate-security.yml as job 'train / gate_security'" in problem


@pytest.mark.parametrize('listed', [
    [], {'other.yml': []}, {'gate-rc2-aot-soak.yml': []}, {'gate-rc2-aot-soak.yml': [{'repo': 'honua-io/x'}]},
    {'gate-rc2-aot-soak.yml': [{'repo': 'honua-io/x', 'workflow': 'x.yml', 'jobs': []}]},
    {'gate-rc2-aot-soak.yml': [{'repo': 'honua-io/x', 'workflow': 'x.yml', 'jobs': ['soak'], 'optional': True}]}])
def test_a_malformed_list_of_testers_is_refused(listed):
    contract = copy.deepcopy(CONTRACT)
    next(row for row in contract['rows'] if row['id'] == 'aot-soak')['producer']['alsoTestedBy'] = listed
    assert any('alsoTestedBy' in problem for problem in promise.contract_problems(contract))


@pytest.mark.parametrize(('named', 'status'), [(SOURCE, 'FAIL'), (OTHER_SOURCE, 'PASS'), (None, 'PASS')])
def test_a_nightly_that_waited_in_its_queue_counts_for_the_server_it_names(github, monkeypatch, named, status):
    before = '2026-12-10T00:20:00Z'
    github.runs[others.NIGHTLY] = [run(1, 'nightly-certification', created_at=before, run_started_at=before)]
    github.jobs[1] = [job('train / gate_security / report', 'failure'), job(f'Candidate server image source {named}', 'success')]
    assert verdict(github, monkeypatch, 'supply')['status'] == status


def test_the_nightly_names_the_server_it_tests():
    nightly = artifacts.load(artifacts.WORKFLOWS / others.NIGHTLY)['jobs']['candidate_server']
    assert nightly['needs'] == 'resolve' and nightly['if'] == "needs.resolve.outputs.no_candidate_yet != 'true'"
    assert nightly['name'] == ('Candidate server ${{ needs.resolve.outputs.server_image }} source ${{ needs.resolve.outputs.server_sha }}')
