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


def test_a_recorded_session_with_no_blocking_findings_passes():
    assert exploratory.exploratory_checks((RECORD, 95), 'found-in/x', counts({})) == (2, 0)


def test_each_open_p0_or_p1_is_a_failed_check():
    assert exploratory.exploratory_checks((RECORD, 95), 'found-in/x',
                                          counts({'priority/P0': 1, 'priority/P1': 2})) == (4, 3)


@pytest.mark.parametrize('session', [(RECORD, 89), ('https://example.com/notes', 120), ('', 120)])
def test_a_short_or_unrecorded_session_fails(session):
    assert exploratory.exploratory_checks(session, 'found-in/x', counts({})) == (2, 1)
