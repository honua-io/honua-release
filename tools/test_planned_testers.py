"""A workflow that waits for a planned case is named until that case is built, and not a day longer."""
from __future__ import annotations

import copy
import json

import pytest

from candidate_lock_file import GATE_PLAN, ROOT
import other_testers
import planned_testers
import release_promise_checks as checks
import release_promise_v2 as promise
import tester_scan
import workflow_artifacts as artifacts

CONTRACT = promise.load_contract()
PLAN = json.loads((ROOT / GATE_PLAN).read_text(encoding='utf-8'))
WAITING = 'gate-upgrade.yml'
HERE = tester_scan.THIS_REPOSITORY
LISTED_HERE = [other for row in CONTRACT['rows'] for listed in row['producer'].get('alsoTestedBy', {}).values() for other in listed
               if other['repo'] == HERE]


def waiting_for(case: str) -> dict:
    return CONTRACT | {planned_testers.FIELD: [{'repo': HERE, 'workflow': WAITING, 'case': case}]}


def test_the_committed_lists_agree_with_the_gate_plan_and_with_each_other():
    assert planned_testers.case_problems(CONTRACT, PLAN) == [] == planned_testers.named_twice(CONTRACT)


def test_a_workflow_that_waits_for_a_case_is_named_for_the_scan():
    source = {WAITING: 'on:\n  workflow_dispatch:\n    inputs:\n      server_image: {type: string}\njobs: {}\n'}
    assert tester_scan.unnamed_testers(waiting_for('upgrade-good-schema'), {HERE: source}) == []
    assert len(tester_scan.unnamed_testers(CONTRACT | {planned_testers.FIELD: []}, {HERE: source})) == 1


@pytest.mark.parametrize(('case', 'problem'), [('install', 'is built'), ('no-such-case', 'is not in the gate plan')])
def test_an_entry_whose_case_is_built_or_unknown_is_refused(case, problem):
    [found] = planned_testers.case_problems(waiting_for(case), PLAN)
    assert WAITING in found and problem in found


def test_a_case_that_is_missing_keeps_its_entry_although_its_producer_is_built():
    plan = copy.deepcopy(PLAN)
    plan['producers']['live-failure-suite']['state'] = 'built'
    assert planned_testers.case_problems(waiting_for('restore_boots_product'), plan) == []
    assert len(planned_testers.case_problems(waiting_for('ecs_task_kill'), plan)) == 1


@pytest.mark.parametrize('listed', [None, {}, [{'repo': HERE, 'workflow': WAITING}], [{'repo': HERE, 'workflow': WAITING, 'case': ''}],
                                    [{'repo': HERE, 'workflow': WAITING, 'case': 'install', 'reason': 'later'}]])
def test_an_entry_without_exactly_a_workflow_and_its_case_is_refused(listed):
    assert any(planned_testers.FIELD in problem for problem in promise.contract_problems(CONTRACT | {planned_testers.FIELD: listed}))


@pytest.mark.parametrize('field', ['notTesters', planned_testers.FIELD])
def test_a_workflow_in_two_lists_is_refused(field):
    other = LISTED_HERE[0]
    [found] = planned_testers.named_twice(CONTRACT | {field: [*CONTRACT[field], other]})
    assert found.startswith(f'{HERE} {other["workflow"]} is in more than one')


@pytest.mark.parametrize('contract', [waiting_for('install'), CONTRACT | {planned_testers.FIELD: [LISTED_HERE[0] | {'case': 'ecs_task_kill'}]}],
                         ids=['a built case', 'two lists'])
def test_validate_reports_a_wrong_entry(monkeypatch, contract):
    class Findings:
        errors: list = []

        def error(self, text: str) -> None:
            self.errors.append(text)
    monkeypatch.setattr(promise, 'load_contract', lambda: contract)
    checks.check_release_promise(Findings())
    assert any(planned_testers.FIELD in error or 'is built' in error for error in Findings.errors)


@pytest.mark.parametrize('listed', LISTED_HERE, ids=lambda listed: listed['workflow'])
def test_every_job_listed_for_a_workflow_of_this_repository_exists(listed):
    jobs = artifacts.load(artifacts.WORKFLOWS / listed['workflow'])['jobs']
    assert {name.split(' / ')[0] for name in listed.get('jobs', ())} <= {job.get('name', key) for key, job in jobs.items()}


@pytest.mark.parametrize('workflow', sorted({
    listed['workflow'] for listed in LISTED_HERE
    if 'server_sha' in ((artifacts.load(artifacts.WORKFLOWS / listed['workflow'])[True].get('workflow_dispatch') or {}).get('inputs') or {})}))
def test_a_workflow_that_is_given_a_server_states_it_in_its_run_name(workflow):
    commit = 'c' * 40
    title = artifacts.load(artifacts.WORKFLOWS / workflow)['run-name'].replace('${{ inputs.server_sha }}', commit)
    assert other_testers.NAMED_SOURCE.search(title)[1] == commit
