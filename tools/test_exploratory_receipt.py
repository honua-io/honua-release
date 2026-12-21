from __future__ import annotations

import json

import pytest
import yaml

import exploratory_receipt as exploratory
from test_release_promise_v2 import CANDIDATE, LOCK_BYTES, OBSERVED

RECORD = 'https://github.com/honua-io/honua-release/issues/1#issuecomment-1'
ISSUE_URL = 'https://github.com/honua-io/honua-release/issues/1'
ISSUE_PATH = 'repos/honua-io/honua-release/issues/1'


def counts(by_priority):
    return lambda label, priority: by_priority.get(priority, 0)


def test_the_findings_label_fits_github_label_names():
    label = exploratory.finding_label(CANDIDATE.id)
    assert label == 'found-in/' + CANDIDATE.id.removeprefix('sha256:')[:12] and len(label) <= 50
    with pytest.raises(ValueError):
        exploratory.finding_label('abc')


def records(documents):
    return lambda path: documents.get(path, {})


COMMENT = 'repos/honua-io/honua-release/issues/comments/1'


RECORDED = f'Session on {CANDIDATE.id}\nSession minutes: 95\n'
ON_ISSUE = 'https://api.github.com/repos/honua-io/honua-release/issues/1'


def comment(body, issue_url=ON_ISSUE):
    return {COMMENT: {'body': body, 'issue_url': issue_url}}


def test_a_recorded_session_with_no_blocking_findings_passes():
    assert exploratory.session_recorded(RECORD, CANDIDATE.id, records(comment(RECORDED)))
    assert exploratory.exploratory_checks(0, exploratory.open_findings('found-in/x', counts({}))) == (2, 0)


def test_each_open_p0_or_p1_is_a_failed_check():
    findings = exploratory.open_findings('found-in/x', counts({'priority/P0': 1, 'priority/P1': 2}))
    assert exploratory.exploratory_checks(0, findings) == (4, 3)
    assert exploratory.exploratory_checks(1, 0) == (2, 1)


@pytest.mark.parametrize('record,bodies', [
    (RECORD, comment(f'Session on {CANDIDATE.id}\nSession minutes: 89')),
    (RECORD, comment(f'Session on {CANDIDATE.id}')),
    (RECORD, comment('Session on another candidate\nSession minutes: 120')),
    (RECORD, comment(RECORDED, 'https://api.github.com/repos/honua-io/honua-release/issues/2')),
    ('https://example.com/notes', {}),
    ('https://github.com/honua-io/honua-release/discussions/3', {}),
])
def test_a_short_unrecorded_or_unrelated_session_is_not_held(record, bodies):
    assert not exploratory.session_recorded(record, CANDIDATE.id, records(bodies))


@pytest.mark.parametrize('result', [{'incomplete_results': True, 'total_count': 0}, {'total_count': 0}])
def test_an_incomplete_search_is_an_error_not_zero_findings(result):
    with pytest.raises(ValueError):
        exploratory.search_open_findings('found-in/x', 'priority/P0', lambda *arguments: result)


@pytest.mark.parametrize('organization,visible', [
    ({'public_repos': 30, 'total_private_repos': 15}, 40),
    ({'public_repos': 30}, 30),
])
def test_a_token_that_cannot_see_every_repository_cannot_count_findings(organization, visible):
    with pytest.raises(ValueError):
        exploratory.require_whole_organization(lambda path: organization, lambda: visible)
    exploratory.require_whole_organization(lambda path: {'public_repos': 30, 'total_private_repos': 15}, lambda: 45)


def test_a_pull_request_cannot_serve_as_a_session_record():
    pr = {ISSUE_PATH: {'body': RECORDED, 'created_at': '2026-12-10T12:00:00Z', 'pull_request': {'url': 'x'}}}
    assert not exploratory.session_recorded(ISSUE_URL, CANDIDATE.id, records(pr))
    issue = {ISSUE_PATH: {'body': RECORDED, 'created_at': '2026-12-10T12:00:00Z'}}
    assert exploratory.session_recorded(ISSUE_URL, CANDIDATE.id, records(issue))


def test_a_candidate_id_prefix_substring_does_not_match():
    extended = {COMMENT: {'body': f'Session on {CANDIDATE.id}a\nSession minutes: 95\n', 'issue_url': ON_ISSUE}}
    assert not exploratory.session_recorded(RECORD, CANDIDATE.id, records(extended))


def test_a_session_record_predating_the_install_run_is_rejected():
    dated = {COMMENT: {'body': RECORDED, 'issue_url': ON_ISSUE, 'created_at': '2026-12-10T09:00:00Z'}}
    expect = exploratory.SessionExpectation(CANDIDATE.id, '2026-12-10T10:00:00Z')
    assert not exploratory.session_recorded(RECORD, expect, records(dated))
    undated = {COMMENT: {'body': RECORDED, 'issue_url': ON_ISSUE}}
    assert not exploratory.session_recorded(RECORD, expect, records(undated))
    fresh = {COMMENT: {'body': RECORDED, 'issue_url': ON_ISSUE, 'created_at': '2026-12-10T11:30:00Z'}}
    assert exploratory.session_recorded(RECORD, expect, records(fresh))


def test_main_refuses_missing_observed_and_fails_on_mismatched_observed(tmp_path, monkeypatch):
    lock = tmp_path / 'lock.json'
    lock.write_bytes(LOCK_BYTES)
    monkeypatch.setattr(exploratory, 'session_recorded', lambda *args: True)
    monkeypatch.setattr(exploratory, 'require_whole_organization', lambda: None)
    monkeypatch.setattr(exploratory, 'open_findings', lambda label: 0)
    base = ['--candidate-id', CANDIDATE.id, '--session-record', RECORD, '--lock', str(lock),
            '--out', str(tmp_path / 'receipts')]
    assert exploratory.main([*base, '--observed', str(tmp_path / 'missing.json')]) == 1
    assert exploratory.main([*base, '--not-before', 'yesterday', '--observed', str(tmp_path / 'missing.json')]) == 1
    bad_obs = tmp_path / 'observed.json'
    bad_obs.write_text(json.dumps({**OBSERVED, 'serverDigest': 'sha256:' + '9' * 64}))
    assert exploratory.main([*base, '--observed', str(bad_obs)]) == 0
    written = json.loads((tmp_path / 'receipts/exploratory.json').read_text())
    assert written['status'] == 'fail' and written['checks']['failed'] == 1


def test_exploratory_workflow_requires_completed_trusted_install_run_and_fresh_session():
    wf = yaml.safe_load((exploratory.TOOLS_DIR.parent / '.github/workflows/exploratory-receipt.yml').read_text())
    steps = wf['jobs']['receipt']['steps']
    check = next(s['run'] for s in steps if s.get('name') == 'Check the explored install belongs to this candidate')
    assert '.head_repository.full_name == "honua-io/honua-release"' in check
    assert '.status == "completed"' in check
    assert 'workflow_dispatch' in check
    write = next(s['run'] for s in steps if s.get('name') == 'Write the exploratory receipt')
    assert '--not-before "$(jq -er \'.run_started_at\' install-run.json)"' in write
