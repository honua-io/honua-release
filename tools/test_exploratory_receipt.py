from __future__ import annotations

import pytest

import exploratory_receipt as exploratory
from test_release_promise_v2 import CANDIDATE

RECORD = 'https://github.com/honua-io/honua-release/issues/1#issuecomment-1'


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
