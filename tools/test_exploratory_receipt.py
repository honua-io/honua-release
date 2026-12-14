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


def records(bodies):
    return lambda path: {'body': bodies.get(path)}


COMMENT = 'repos/honua-io/honua-release/issues/comments/1'


def test_a_recorded_session_with_no_blocking_findings_passes():
    assert exploratory.session_recorded((RECORD, 95), CANDIDATE.id, records({COMMENT: f'Session on {CANDIDATE.id}'}))
    assert exploratory.exploratory_checks(True, 'found-in/x', counts({})) == (2, 0)


def test_each_open_p0_or_p1_is_a_failed_check():
    assert exploratory.exploratory_checks(True, 'found-in/x',
                                          counts({'priority/P0': 1, 'priority/P1': 2})) == (4, 3)
    assert exploratory.exploratory_checks(False, 'found-in/x', counts({})) == (2, 1)


@pytest.mark.parametrize('session,bodies', [
    ((RECORD, 89), {COMMENT: CANDIDATE.id}),
    ((RECORD, 120), {COMMENT: 'a session on another candidate'}),
    (('https://example.com/notes', 120), {}),
    (('https://github.com/honua-io/honua-release/discussions/3', 120), {}),
])
def test_a_short_unrecorded_or_other_candidate_session_is_not_held(session, bodies):
    assert not exploratory.session_recorded(session, CANDIDATE.id, records(bodies))


@pytest.mark.parametrize('result', [{'incomplete_results': True, 'total_count': 0}, {'total_count': 0}])
def test_an_incomplete_search_is_an_error_not_zero_findings(result):
    with pytest.raises(ValueError):
        exploratory.search_open_findings('found-in/x', 'priority/P0', lambda *arguments: result)
