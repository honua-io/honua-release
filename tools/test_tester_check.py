"""Only a recent pass of the scheduled check, on the list that is in use, clears the blocking limit."""
from __future__ import annotations

import datetime as dt
import urllib.error

import pytest

from candidate_lock_file import RELEASE_PROMISE, ReleaseRepository
import release_promise_v2 as promise
import tester_check
import tester_scan
import workflow_artifacts as artifacts

NOW = dt.datetime(2026, 12, 30, 12, tzinfo=dt.timezone.utc)
BLOCKED = (promise.UNCHECKED_TESTERS,)
CHECKED = ReleaseRepository().file('HEAD', RELEASE_PROMISE)


def passed(**changes) -> dict:
    return {'conclusion': 'success', 'head_branch': 'trunk', 'event': 'schedule', 'head_sha': 'HEAD',
            'run_started_at': '2026-12-30T09:41:00Z'} | changes


def limits(*runs: dict, contract: bytes = CHECKED) -> tuple:
    return tester_check.blocking_limits(lambda url: {'workflow_runs': list(runs)}, contract, NOW)


def test_a_recent_pass_on_the_same_list_clears_the_limit():
    assert limits(passed()) == () and limits(passed(run_started_at='2026-12-28T12:00:00Z')) == ()


@pytest.mark.parametrize('changes', [
    {'conclusion': 'failure'}, {'head_branch': 'feature'}, {'event': 'pull_request'}, {'run_started_at': '2026-12-28T11:59:59Z'},
    {'run_started_at': '2026-12-30T12:00:01Z'}, {'run_started_at': None}, {'head_sha': '0' * 40}])
def test_any_other_result_keeps_the_limit(changes):
    assert limits(passed(**changes)) == BLOCKED


def test_a_changed_list_a_missing_check_and_a_refused_read_keep_the_limit():
    def refuse(url):
        raise urllib.error.HTTPError(url, 403, 'rate limit exceeded', None, None)
    assert limits(passed(), contract=CHECKED + b' ') == limits() == BLOCKED
    assert limits(passed(conclusion='failure'), passed()) == BLOCKED
    assert tester_check.blocking_limits(refuse, CHECKED, NOW) == BLOCKED


def test_the_check_runs_the_scan_every_day_and_whenever_the_list_changes_on_trunk():
    workflow = artifacts.load(artifacts.WORKFLOWS / tester_check.WORKFLOW)
    triggers = tester_scan._triggers((artifacts.WORKFLOWS / tester_check.WORKFLOW).read_text())
    assert triggers['schedule'] and triggers['push']['branches'] == ['trunk'] and RELEASE_PROMISE in triggers['push']['paths']
    [scan] = workflow['jobs'].values()
    assert scan['steps'][-1]['run'] == 'python3 tools/tester_scan.py' and 'continue-on-error' not in str(scan)
