"""Evidence counts only for as long as its producer declares, and a result that never expires names the server it tested."""
from __future__ import annotations

import copy
import datetime as dt

import pytest

import release_gates as gates
from test_release_gates import (  # noqa: F401
    NOW, OBSERVED_AT, PLAN, PLANNED_CASES, PROMISE, SERVER, reasons_of_red_cases, run)
import workflow_artifacts as artifacts

EVIDENCE_FILES = {name: 'case-results.json' if producer['evidence'] == 'case-results' else 'release-promise-report.json'
                  for name, producer in PLAN['producers'].items() if producer['evidence'] != 'promise-receipts'}
PLAN_AGES = {'commit-evidence': 'sourceCommit', 'other-conformance-suites': 'serverDigest', 'parameter-packages': 7,
             'live-failure-suite': 7, 'stack-changes': 7, 'agent-evals': 7, 'sdk-eval': 7}
UNDATED = {'in the future': '2026-12-20T10:30:00Z', 'not dated': None, 'not a time': 'today',
           'before the source commit': '2026-10-08T23:59:59Z'}
EVERY_CASE = [(case, producer) for cases in PLANNED_CASES.values() for case, producer in cases.items()]


def declared_age(case: str, producer: str) -> dict:
    return next((row['producer'] for row in PROMISE['rows'] if row['id'] == case), PLAN['producers'][producer])


def date_case(run, case: str, observed_at: object) -> None:  # noqa: F811
    producer = dict(EVERY_CASE)[case]
    if producer in EVIDENCE_FILES:
        run.edit(producer, EVIDENCE_FILES[producer], lambda document: next(
            entry for entry in document.get('cases') or document['rows'] if entry['id'] == case).update(observedAt=observed_at))
    else:
        run.edit(producer, f'{case}.json', lambda document: document.update(observedAt=observed_at))


def test_every_producer_of_case_results_declares_how_long_they_count():
    assert {name: producer.get('expiresAfterDays') or producer.get('boundTo') for name, producer in PLAN['producers'].items()
            if producer['evidence'] == 'case-results'} == PLAN_AGES


@pytest.mark.parametrize('observed_at', UNDATED.values(), ids=UNDATED.keys())
@pytest.mark.parametrize('case', dict(EVERY_CASE))
def test_no_case_counts_without_a_date_between_the_source_commit_and_now(run, case, observed_at):  # noqa: F811
    run.source_committed_at = '2026-10-09T00:00:00Z'
    date_case(run, case, observed_at)
    red = reasons_of_red_cases(run.verdict())
    assert set(red) == {case} and 'observed' in red[case]


@pytest.mark.parametrize(('case', 'producer'), EVERY_CASE)
def test_a_case_expires_exactly_when_its_producer_says_so(run, case, producer):  # noqa: F811
    run.source_committed_at = '2026-10-09T00:00:00Z'
    age = declared_age(case, producer)
    limit = NOW - dt.timedelta(days=age.get('expiresAfterDays', 60))
    date_case(run, case, f'{limit:%Y-%m-%dT%H:%M:%SZ}')
    assert run.verdict()['verdict'] == gates.PROVEN
    date_case(run, case, f'{limit - dt.timedelta(seconds=1):%Y-%m-%dT%H:%M:%SZ}')
    red = reasons_of_red_cases(run.verdict())
    assert red == {} if 'boundTo' in age else f'not in the last {age["expiresAfterDays"]} days' in red[case]


@pytest.mark.parametrize(('producer', 'change', 'problem'), [
    ('sdk-eval', {'expiresAfterDays': None}, 'positive number'), ('sdk-eval', {'boundTo': 'serverDigest'}, 'exactly one'),
    ('commit-evidence', {'boundTo': 'serverDigest'}, 'must be sourceCommit'), ('candidate-round', {'expiresAfterDays': 30}, 'release promise say'),
    ('image-evidence', {'boundTo': 'serverDigest'}, 'release promise say')])
def test_a_plan_that_does_not_say_how_long_evidence_counts_is_refused(producer, change, problem):
    plan = copy.deepcopy(PLAN)
    plan['producers'][producer].update(change)
    assert any(producer in found and problem in found for found in gates.plan_problems(plan))


def test_a_producer_without_an_age_and_a_live_one_that_never_expires_are_refused():
    plan = copy.deepcopy(PLAN)
    del plan['producers']['agent-evals']['expiresAfterDays'], plan['producers']['stack-changes']['expiresAfterDays']
    plan['producers']['stack-changes']['boundTo'] = 'serverDigest'
    assert gates.plan_problems(plan) == ['producer stack-changes: a live result expires',
                                         'producer agent-evals: exactly one of expiresAfterDays and boundTo is required']


@pytest.mark.parametrize(('tested', 'problem'), [
    (None, 'does not name the serverDigest'), ({}, 'does not name the serverDigest'), ('the locked image', 'does not name the serverDigest'),
    ({'sourceCommit': SERVER['sourceCommit']}, 'does not name the serverDigest'), ({'serverDigest': 'sha256:' + 'f' * 64}, "not the candidate's server"),
    ({'serverDigest': None}, "not the candidate's server"), (SERVER | {'sourceCommit': 'f' * 40}, "not the candidate's server"),
    ({'serverDigest': SERVER['serverDigest'], 'tag': 'nightly'}, "not the candidate's server")])
def test_a_bound_result_counts_only_for_the_server_it_names(run, tested, problem):  # noqa: F811
    def change(document: dict) -> None:
        document['cases'][0]['tested'] = tested
    run.edit('other-conformance-suites', 'case-results.json', change)
    red = reasons_of_red_cases(run.verdict())
    assert set(red) == {'other-conformance'} and problem in red['other-conformance']


@pytest.mark.parametrize(('tested', 'status'), [(SERVER, gates.PROVEN), ({'serverDigest': 'sha256:' + 'f' * 64}, gates.RED), ({}, gates.RED)])
def test_a_result_that_expires_is_red_when_it_names_another_server(run, tested, status):  # noqa: F811
    run.edit('sdk-eval', 'case-results.json', lambda document: document['cases'][0].update(tested=tested))
    assert run.verdict()['verdict'] == status


@pytest.mark.parametrize('producer', sorted(name for name, listed in PLAN['producers'].items() if 'expiresAfterDays' in listed and not listed['liveAws']))
def test_evidence_that_can_go_stale_must_expire(producer):
    plan = copy.deepcopy(PLAN)
    del plan['producers'][producer]['expiresAfterDays']
    plan['producers'][producer]['boundTo'] = 'serverDigest'
    assert gates.plan_problems(plan) == [f'producer {producer}: its evidence can go stale, so it must declare expiresAfterDays']


@pytest.mark.parametrize('workflow', ['gate-agent-safety.yml', 'gate-security-regression.yml'])
def test_a_receipt_that_does_not_expire_is_kept_as_long_as_github_allows(workflow):
    steps = [step for job in artifacts.load(artifacts.WORKFLOWS / workflow)['jobs'].values() for step in job.get('steps', ())]
    [kept] = [step['with']['retention-days'] for step in steps if step.get('with', {}).get('name') == 'release-promise-receipts']
    assert kept == 90


def test_evidence_from_the_moment_of_the_source_commit_counts_and_nothing_does_without_that_moment(run):  # noqa: F811
    run.source_committed_at = OBSERVED_AT
    assert run.verdict()['verdict'] == gates.PROVEN
    run.source_committed_at = None
    verdict = run.verdict()
    assert verdict['verdict'] == gates.RED and {item['status'] for item in verdict['gates']} == {gates.RED}
