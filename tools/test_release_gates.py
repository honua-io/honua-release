"""Every known way to look green without proof ends in a verdict that is not proven."""
from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path

import pytest

from candidate_lock_file import GATE_PLAN, RELEASE_PROMISE, ROOT, canonical_bytes, sha256
from live_failure_suite import CASES
from commit_evidence import NOT_RUN
import driver_history
import release_gates as gates
import release_promise_v2 as promise
from test_release_promise_v2 import CANDIDATE, LOCK_BYTES, NOW, receipt
import workflow_artifacts as artifacts

PLAN = json.loads((ROOT / GATE_PLAN).read_text(encoding='utf-8'))
LOCKED = {'platformRelease': '2026.1-rc.4', 'platformLockSha256': sha256(LOCK_BYTES),
          'previousRelease': {'tag': '2026.1-rc.3'}}
SERVER = {'serverDigest': CANDIDATE.identities['serverDigest'], 'sourceCommit': CANDIDATE.server_sha}
LOCK = canonical_bytes(LOCKED)
FIRST_RELEASE_LOCK = canonical_bytes(LOCKED | {'platformRelease': '2026.1-rc.3', 'previousRelease': None})
PROMISE = json.loads((ROOT / RELEASE_PROMISE).read_text(encoding='utf-8'))
PLANNED_CASES = {
    'installs': {'install': 'candidate-round', 'every-template-condition': 'parameter-packages'},
    'serves': {'server-test-shards': 'commit-evidence', 'api-surface': 'commit-evidence',
               'authorization-matrix': 'commit-evidence', 'aot-build': 'commit-evidence',
               'format-and-protocol-conformance': 'commit-evidence', 'other-conformance': 'other-conformance-suites',
               'full-ci': 'image-evidence', 'cite': 'image-evidence', 'aot-regression': 'image-evidence',
               'aot-soak': 'image-evidence', 'security-regression': 'image-evidence', 'supply': 'image-evidence',
               'sdk-contract': 'image-evidence', 'journey-installed': 'pinned-console-journey',
               'clients-through-waf': 'candidate-round', 'live-regression': 'candidate-round'},
    'runs-itself': {'runs-itself': 'candidate-round', 'ecs_task_kill': 'live-failure-suite',
                    'database_failover': 'live-failure-suite', 'worker_killed_mid_job': 'live-failure-suite',
                    'bad_config_push': 'live-failure-suite', 'bad_image_deploy': 'live-failure-suite',
                    'expired_credential': 'live-failure-suite', 'storage_outage': 'live-failure-suite',
                    'storage_throttled': 'live-failure-suite', 'database_connections_exhausted': 'live-failure-suite',
                    'zone_loss': 'live-failure-suite', 'origin_unreachable': 'live-failure-suite',
                    'restore_boots_product': 'live-failure-suite'},
    'safe-to-change': {'bake_time_synthetic_probe': 'live-failure-suite', 'upgrade_good_image': 'live-failure-suite',
                       'upgrade_bad_image': 'live-failure-suite', 'upgrade_good_config': 'live-failure-suite',
                       'upgrade_bad_config': 'live-failure-suite', 'mixed_load_rolling_update': 'live-failure-suite',
                       'failed_rollback_repaired': 'live-failure-suite',
                       'upgrade-good-template': 'stack-changes',
                       'upgrade-bad-template': 'stack-changes', 'upgrade-good-schema': 'stack-changes',
                       'upgrade-bad-schema': 'stack-changes', 'previous-image-on-new-schema': 'commit-evidence'},
    'agent-operates': {'agent-default-deny': 'image-evidence', 'install-parameters-eval': 'agent-evals',
                       'operate-eval': 'agent-evals'},
    'agent-builds': {'javascript-sdk-eval': 'sdk-eval'},
}
DRIVER = artifacts.WORKFLOWS / 'release-gates.yml'
RUN_URL = 'https://github.com/honua-io/honua-release/actions/runs/1'
SUITE = 'live-failure-suite'
LIVE_ONLY_ONCE = 'inputs.live_aws && github.run_attempt == 1'
OBSERVED_AT = '2026-12-10T10:30:00Z'


def every_producer_built() -> dict:
    plan = copy.deepcopy(PLAN)
    for producer in plan['producers'].values():
        producer.pop('missing', None)
        producer['state'] = gates.BUILT
    for case in (case for gate in plan['gates'] for case in gate['cases'] if case.pop('missing', None)):
        case['fault'].setdefault('maxRecoverySeconds', 900)
    return plan


def passing_proof(rule: dict) -> dict:
    healed = {'what': rule.get('event'), 'at': '2026-12-10T01:00:00Z', 'jobFinished': True, 'tookSeconds': rule.get('maxRecoverySeconds')}
    return {'setting': rule['setting'], 'notice': rule.get('notice'),
            'events': dict.fromkeys(rule.get('jobsFinishAfter', ()) if 'event' in rule else (), healed), 'holds': dict.fromkeys(rule['holds'], True),
            'recoverySeconds': rule.get('maxRecoverySeconds', 900), 'readOutageSeconds': rule.get('maxReadOutageSeconds', 0),
            'jobs': dict.fromkeys(rule.get('jobsFinishAfter', ()), 'completed'),
            'manualSteps': rule.get('documentedSteps', []), 'faultConfirmed': True, 'lostWrites': 0}


FAULT_RULES = {case['id']: case['fault'] for gate in PLAN['gates'] for case in gate['cases'] if 'fault' in case}


def every_row_counted() -> dict:
    contract = copy.deepcopy(PROMISE)
    for row in contract['rows']:
        row['producer']['state'] = gates.BUILT
    return contract


def planned_cases(producer: str) -> list[str]:
    return [case['id'] for gate in PLAN['gates'] for case in gate['cases'] if case['producer'] == producer]


class DriverRun:
    """The evidence of a run in which every gate passed, for a test to spoil."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.plan = every_producer_built()
        self.release_promise = every_row_counted()
        self.jobs = {name: {'result': 'success'} for name in self.plan['producers']}
        self.live_aws = True
        self.lock = LOCK
        self.history = {'runs': [], 'not_counted': [], 'gaps': []}
        self.source_committed_at = '2026-12-01T00:00:00Z'
        for name, producer in self.plan['producers'].items():
            (directory / name).mkdir()
            getattr(self, '_pass_' + producer['evidence'].replace('-', '_'))(name)

    def _pass_promise_receipts(self, producer: str) -> None:
        for case in planned_cases(producer):
            self.write(producer, f'{case}.json', receipt(case))

    def _pass_promise_report(self, producer: str) -> None:
        self.write(producer, 'release-promise-report.json', {
            'schema': promise.REPORT_SCHEMA, 'candidateId': sha256(LOCK_BYTES),
            'blockingLimits': [],
            'rows': [{'id': case, 'status': 'PASS', 'runs': [RUN_URL], 'observedAt': OBSERVED_AT} for case in planned_cases(producer)]})

    def _pass_case_results(self, producer: str) -> None:
        self.write(producer, 'case-results.json', {
            'schema': gates.CASE_RESULTS_SCHEMA, 'producer': producer, 'candidateLockSha256': sha256(LOCK),
            'cases': [{'id': case, 'status': 'passed', 'evidence': RUN_URL, 'observedAt': OBSERVED_AT} | self.tested(producer) | ({'proof': passing_proof(FAULT_RULES[case])} if case in FAULT_RULES else {}) for case in planned_cases(producer)]})

    def tested(self, producer: str) -> dict:
        bound = self.plan['producers'][producer].get('boundTo')
        return {'tested': {bound: SERVER[bound]}} if bound else {}

    def write(self, producer: str, name: str, document: object) -> None:
        (self.directory / producer / name).write_text(json.dumps(document), encoding='utf-8')

    def edit(self, producer: str, name: str, change) -> None:
        document = json.loads((self.directory / producer / name).read_text(encoding='utf-8'))
        change(document)
        self.write(producer, name, document)

    def verdict(self) -> dict:
        return gates.judge(self.plan, gates.Round(
            self.lock, LOCK_BYTES, self.release_promise, self.jobs, self.directory, self.live_aws, RUN_URL,
            gates.History(**{name: tuple(found) for name, found in self.history.items()},
                          source_committed_at=self.source_committed_at), NOW))


    def judge_first_release(self) -> None:
        self.lock = FIRST_RELEASE_LOCK
        for producer, planned in self.plan['producers'].items():
            if planned['evidence'] == 'case-results':
                self.edit(producer, 'case-results.json',
                          lambda document: document.update(candidateLockSha256=sha256(self.lock)))

    def report_no_earlier_release(self, case: str) -> None:
        def report(document: dict) -> None:
            entry = next(entry for entry in document['cases'] if entry['id'] == case)
            entry.update(status='no-earlier-release', evidence=None, detail='no earlier release to upgrade from')
        self.edit('commit-evidence', 'case-results.json', report)


@pytest.fixture
def run(tmp_path) -> DriverRun:
    return DriverRun(tmp_path)


def gate(verdict: dict, name: str) -> dict:
    return next(item for item in verdict['gates'] if item['gate'] == name)


def test_a_candidate_with_every_case_proven_is_the_only_green(run):
    verdict = run.verdict()
    assert verdict['verdict'] == gates.PROVEN
    assert all(item['planned'] == item['executed'] == item['proven'] > 0 for item in verdict['gates'])


def test_a_first_release_shows_that_it_has_no_earlier_release_and_can_be_green(run):
    run.judge_first_release()
    run.report_no_earlier_release('previous-image-on-new-schema')
    verdict = run.verdict()
    changes = gate(verdict, 'safe-to-change')
    assert verdict['verdict'] == changes['status'] == gates.PROVEN
    assert changes['executed'] == changes['proven'] == changes['planned'] - 1
    assert '| safe-to-change | previous-image-on-new-schema | no-earlier-release | no earlier release to upgrade from |' \
        in gates.render_markdown(verdict)


def test_a_candidate_with_a_previous_release_cannot_claim_to_have_none(run):
    run.report_no_earlier_release('previous-image-on-new-schema')
    assert gate(run.verdict(), 'safe-to-change')['status'] == gates.RED


def test_no_other_case_can_go_without_an_earlier_release(run):
    run.judge_first_release()
    run.report_no_earlier_release('api-surface')
    assert gate(run.verdict(), 'serves')['status'] == gates.RED


def test_a_failed_job_cannot_report_that_there_is_no_earlier_release(run):
    run.judge_first_release()
    run.report_no_earlier_release('previous-image-on-new-schema')
    run.jobs['commit-evidence'] = {'result': 'failure'}
    assert gate(run.verdict(), 'safe-to-change')['status'] == gates.RED


@pytest.mark.parametrize('result', ['failure', 'cancelled', 'skipped', 'timed_out', '', None])
@pytest.mark.parametrize('producer', PLAN['producers'])
def test_passing_evidence_from_a_job_that_did_not_succeed_is_red(run, producer, result):
    run.jobs[producer] = {'result': result}
    assert run.verdict()['verdict'] == gates.RED


@pytest.mark.parametrize('producer', PLAN['producers'])
def test_a_producer_the_driver_never_ran_is_red(run, producer):
    del run.jobs[producer]
    assert run.verdict()['verdict'] == gates.RED


@pytest.mark.parametrize('producer', PLAN['producers'])
def test_a_green_job_without_evidence_is_red(run, producer):
    for path in (run.directory / producer).iterdir():
        path.unlink()
    assert run.verdict()['verdict'] == gates.RED


@pytest.mark.parametrize('content', ['', 'null', '[]', '{}', '{"status": "pass"}'])
@pytest.mark.parametrize('producer', PLAN['producers'])
def test_unreadable_or_empty_evidence_is_red(run, producer, content):
    for path in (run.directory / producer).iterdir():
        path.write_text(content, encoding='utf-8')
    assert run.verdict()['verdict'] == gates.RED


@pytest.mark.parametrize('status', ['blocked', 'skipped', 'failed', 'expected_fail', 'pass', 'PASSED', '', None, True])
def test_only_the_word_passed_passes_a_case(run, status):
    run.edit(SUITE, 'case-results.json', lambda document: document['cases'][0].update(status=status))
    assert gate(run.verdict(), 'runs-itself')['status'] == gates.RED


CASE_RESULT_SPOILERS = {
    'zero cases': lambda document: document.update(cases=[]),
    'fewer cases than planned': lambda document: document['cases'].pop(),
    'one case reported twice': lambda document: document['cases'].append(document['cases'][0]),
    'a case no gate plans': lambda document: document['cases'].append({'id': 'surprise', 'status': 'failed'}),
    'cases is not a list': lambda document: document.update(cases={'ecs_task_kill': 'passed'}),
    'another candidate': lambda document: document.update(candidateLockSha256='sha256:' + '0' * 64),
    'no candidate': lambda document: document.pop('candidateLockSha256'),
    'another producer': lambda document: document.update(producer='agent-evals'),
    'a pass without evidence': lambda document: document['cases'][0].pop('evidence'),
    'a pass that links no run': lambda document: document['cases'][0].update(evidence='https://'),
}


@pytest.mark.parametrize('spoil', CASE_RESULT_SPOILERS.values(), ids=CASE_RESULT_SPOILERS.keys())
def test_incomplete_or_foreign_case_results_are_red(run, spoil):
    run.edit(SUITE, 'case-results.json', spoil)
    assert run.verdict()['verdict'] == gates.RED


RECEIPT_SPOILERS = {
    'no checks ran': {'checks': {'total': 0, 'failed': 0}},
    'a check failed': {'checks': {'total': 7, 'failed': 1}},
    'not executed': {'executed': False},
    'blocked': {'status': 'blocked'},
    'another candidate': {'candidateId': 'sha256:' + '0' * 64},
    'another image': {'observed': {'serverDigest': 'sha256:' + '0' * 64}},
}


@pytest.mark.parametrize('changes', RECEIPT_SPOILERS.values(), ids=RECEIPT_SPOILERS.keys())
def test_a_promise_receipt_that_proves_nothing_is_red(run, changes):
    run.write('candidate-round', 'install.json', receipt('install', **changes))
    assert gate(run.verdict(), 'installs')['status'] == gates.RED


REPORT_SPOILERS = {
    'waived row': lambda report: report['rows'][0].update(status='WAIVED'),
    'failed row': lambda report: report['rows'][0].update(status='FAIL'),
    'missing row': lambda report: report['rows'].pop(0),
    'row without a run': lambda report: report['rows'][0].update(runs=[]),
    'row with an unnamed run': lambda report: report['rows'][0].update(runs=[None]),
    'another candidate': lambda report: report.update(candidateId='sha256:' + '0' * 64),
}


@pytest.mark.parametrize('spoil', REPORT_SPOILERS.values(), ids=REPORT_SPOILERS.keys())
def test_a_promise_report_that_proves_nothing_is_red(run, spoil):
    run.edit('image-evidence', 'release-promise-report.json', spoil)
    assert gate(run.verdict(), 'serves')['status'] == gates.RED


def test_an_unbuilt_producer_is_not_proven_even_with_passing_evidence(run):
    run.plan['producers']['sdk-eval'] = PLAN['producers']['sdk-eval']
    verdict = run.verdict()
    assert gate(verdict, 'agent-builds')['status'] == gates.NOT_PROVEN and verdict['verdict'] == gates.NOT_PROVEN


def test_a_row_the_release_promise_does_not_count_is_not_proven(run):
    run.release_promise = PROMISE
    verdict = run.verdict()
    assert gate(verdict, 'installs')['status'] == gates.NOT_PROVEN and verdict['verdict'] == gates.NOT_PROVEN


def test_every_proven_case_links_the_run_that_proved_it(run):
    assert all(case['sources'] == [RUN_URL] for item in run.verdict()['gates'] for case in item['cases'])


def test_a_run_without_live_aws_is_never_proven(run):
    run.live_aws = False
    verdict = run.verdict()
    assert verdict['verdict'] == gates.NOT_PROVEN
    assert {name for name in gates.GATE_IDS if gate(verdict, name)['status'] == gates.NOT_PROVEN} == {
        'installs', 'serves', 'runs-itself', 'safe-to-change'}


def report_as_not_run(run: DriverRun, producer: str) -> None:
    if producer == 'image-evidence':
        run.edit(producer, 'release-promise-report.json', lambda report: report['rows'][0].update(status=promise.NOT_RUN))
    else:
        run.edit(producer, 'case-results.json', lambda document: document['cases'][0].update(status=NOT_RUN))


@pytest.mark.parametrize('producer', ['image-evidence', 'commit-evidence'])
def test_a_test_nobody_ran_for_the_candidate_is_not_proven_and_not_executed(run, producer):
    report_as_not_run(run, producer)
    serves = gate(run.verdict(), 'serves')
    assert serves['status'] == gates.NOT_PROVEN and serves['executed'] == serves['proven'] == serves['planned'] - 1


@pytest.mark.parametrize('producer', ['image-evidence', 'commit-evidence'])
def test_a_producer_that_failed_cannot_say_a_test_was_not_run(run, producer):
    report_as_not_run(run, producer)
    run.jobs[producer] = {'result': 'failure'}
    assert gate(run.verdict(), 'serves')['status'] == gates.RED


def test_a_live_producer_that_was_asked_to_run_cannot_say_it_did_not(run):
    report_as_not_run(run, SUITE)
    assert run.verdict()['verdict'] == gates.RED


def test_red_outranks_not_proven(run):
    run.live_aws = False
    run.jobs['image-evidence'] = {'result': 'cancelled'}
    assert run.verdict()['verdict'] == gates.RED


FAILED_RUN = 'https://github.com/honua-io/honua-release/actions/runs/0'
REFUSED = 'AWS refused the alarms'
CALL = {'called': 'DescribeAlarms', 'code': 'AccessDenied', 'at': '2026-12-29T10:00:00Z', 'refusal': REFUSED}


def fail_first_case(run: DriverRun, **record) -> None:
    run.edit(SUITE, 'case-results.json',
             lambda document: document['cases'][0].update({'status': 'failed', 'detail': REFUSED, 'evidence': None} | record))


def remember(run: DriverRun, verdict: dict | None, started: tuple = (f'{SUITE} / run',)) -> None:
    run.history['runs'].append({'run': FAILED_RUN, 'actor': 'someone', 'verdict': verdict, 'started': list(started)})


def become_earlier(run: DriverRun, **record) -> None:
    """Judge a run in which the suite's first case failed, and keep its verdict beside the all-passing run."""
    passing = json.loads((run.directory / SUITE / 'case-results.json').read_text(encoding='utf-8'))
    fail_first_case(run, **record)
    remember(run, json.loads(json.dumps(run.verdict())))
    run.write(SUITE, 'case-results.json', passing)


def reasons_of_red_cases(verdict: dict) -> dict:
    return {case['id']: case['reason'] for item in verdict['gates'] for case in item['cases'] if case['status'] == gates.RED}


@pytest.mark.parametrize('record', [
    {}, {'problems': [REFUSED]}, {'refusedCalls': [CALL]}, {'problems': [REFUSED, 'a write was lost'], 'refusedCalls': [CALL]},
    {'problems': [REFUSED], 'refusedCalls': [CALL], 'detail': '3 acknowledged writes were lost'},
    {'problems': [REFUSED], 'refusedCalls': [CALL], 'lostWrites': 3}, {'excuse': 'the role lacked a grant'}],
    ids=['no record', 'no refused call', 'no problems', 'another problem', 'another detail', 'a field nobody reads', 'an excuse'])
def test_a_live_case_that_failed_before_stays_red_without_a_proven_fault(run, record):
    become_earlier(run, **record)
    [reason] = reasons_of_red_cases(run.verdict()).values()
    assert FAILED_RUN in reason


def test_a_live_case_lost_to_aws_is_retried_once_and_both_runs_are_shown(run):
    become_earlier(run, problems=[REFUSED], refusedCalls=[CALL])
    verdict = run.verdict()
    [retried] = [case for item in verdict['gates'] for case in item['cases'] if case['retries']]
    assert verdict['verdict'] == gates.PROVEN and retried['sources'] == [RUN_URL, FAILED_RUN]
    assert retried['retries'][0]['failedRun'] == FAILED_RUN and 'AccessDenied' in retried['retries'][0]['fault']
    assert f'{FAILED_RUN}: failed: {REFUSED}' in gates.render_markdown(verdict)
    become_earlier(run, problems=[REFUSED], refusedCalls=[CALL])
    assert run.verdict()['verdict'] == gates.RED


def test_an_earlier_run_that_did_not_ask_for_live_cases_says_nothing(run):
    run.live_aws = False
    earlier = run.verdict()
    run.live_aws = True
    remember(run, earlier)
    assert run.verdict()['verdict'] == gates.PROVEN


@pytest.mark.parametrize('verdict', [None, gates.refused('no history'), {'problems': ['a gap'], 'gates': []}],
                         ids=['no verdict', 'a refused verdict', 'a verdict with a problem'])
def test_a_run_without_a_complete_verdict_is_red_for_every_live_case_it_started(run, verdict):
    remember(run, verdict)
    reasons = reasons_of_red_cases(run.verdict())
    assert set(reasons) == set(planned_cases(SUITE)) and all(FAILED_RUN in reason for reason in reasons.values())
    run.history['runs'] = []
    remember(run, verdict, started=('lock',))
    after = run.verdict()
    assert after['verdict'] == gates.PROVEN
    assert after['notCounted'] == [{'run': FAILED_RUN, 'actor': 'someone', 'reason': 'it ended before any live case started'}]


def test_a_run_that_fails_and_cannot_read_its_history_is_not_forgotten(command, run):
    """The next run reads what the refused one really wrote."""
    command.earlier.unlink()
    refused = command()[1]
    remember(run, refused)
    assert refused['verdict'] == gates.RED and run.verdict()['verdict'] == gates.RED


@pytest.mark.parametrize('spoil', [
    lambda report: report.update(blockingLimits=[promise.UNCHECKED_TESTERS]), lambda report: report.pop('blockingLimits')])
def test_no_verdict_is_green_until_the_list_of_testers_is_checked(run, spoil):
    run.edit('image-evidence', 'release-promise-report.json', spoil)
    verdict = run.verdict()
    assert verdict['verdict'] == gates.NOT_PROVEN and verdict['blockingLimits'] == [promise.UNCHECKED_TESTERS]
    assert {item['status'] for item in verdict['gates']} == {gates.NOT_PROVEN}
    assert promise.UNCHECKED_TESTERS in gates.render_markdown(verdict)
    fail_first_case(run)
    assert run.verdict()['verdict'] == gates.RED


def test_a_second_driver_dispatch_does_not_wait():
    driver = artifacts.load(DRIVER)
    names = [step.get('name') for step in driver['jobs']['lock']['steps']]
    assert 'concurrency' not in driver and names[3] == 'Refuse a dispatch while another run is active'
    assert 'driver_history.py alone' in driver['jobs']['lock']['steps'][3]['run']


def test_a_gap_in_the_drivers_history_is_red(run):
    run.history['gaps'].append('runs are missing on GitHub')
    verdict = run.verdict()
    assert verdict['verdict'] == gates.RED and 'runs are missing on GitHub' in gates.render_markdown(verdict)
    assert all(limit in gates.render_markdown(verdict) for limit in gates.HISTORY_LIMITS)


def test_a_retry_of_an_image_row_is_shown_in_the_verdict(run):
    retry = {'workflow': 'x.yml', 'failedRun': FAILED_RUN, 'problem': 'run conclusion failure', 'fault': 'no step', 'retryRun': RUN_URL}
    run.edit('image-evidence', 'release-promise-report.json', lambda report: report['rows'][0].update(retries=[retry]))
    verdict = run.verdict()
    [retried] = [case for case in gate(verdict, 'serves')['cases'] if case['retries']]
    assert retried['sources'] == [RUN_URL, FAILED_RUN] and FAILED_RUN in gates.render_markdown(verdict)


def test_every_run_that_does_not_count_is_listed_and_costs_nothing(run):
    waited = {'run': f'{RUN_URL}1', 'actor': 'someone', 'reason': 'cancelled before any step ran'}
    refused = {'run': f'{RUN_URL}2', 'actor': None, 'reason': 'its inputs were refused'}
    run.history['not_counted'].append(waited)
    run.edit('image-evidence', 'release-promise-report.json', lambda report: report['rows'][0].update(notCounted=[refused]))
    verdict = run.verdict()
    listed = gates.render_markdown(verdict)
    assert verdict['verdict'] == gates.PROVEN and verdict['notCounted'] == [waited]
    assert f'| {waited["run"]} | someone | cancelled before any step ran |' in listed and refused['run'] in listed


EVIDENCE_FILES = {name: 'case-results.json' if producer['evidence'] == 'case-results' else 'release-promise-report.json'
                  for name, producer in PLAN['producers'].items() if producer['evidence'] != 'promise-receipts'}
PLAN_AGES = {'commit-evidence': 'sourceCommit', 'other-conformance-suites': 'serverDigest', 'parameter-packages': 7,
             'live-failure-suite': 7, 'stack-changes': 7, 'agent-evals': 7, 'sdk-eval': 7}
UNDATED = {'in the future': '2026-12-20T10:30:00Z', 'not dated': None, 'not a time': 'today',
           'before the source commit': '2026-10-08T23:59:59Z'}
EVERY_CASE = [(case, producer) for cases in PLANNED_CASES.values() for case, producer in cases.items()]


def declared_age(case: str, producer: str) -> dict:
    return next((row['producer'] for row in PROMISE['rows'] if row['id'] == case), PLAN['producers'][producer])


def date_case(run, case: str, observed_at: object) -> None:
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
def test_no_case_counts_without_a_date_between_the_source_commit_and_now(run, case, observed_at):
    run.source_committed_at = '2026-10-09T00:00:00Z'
    date_case(run, case, observed_at)
    red = reasons_of_red_cases(run.verdict())
    assert set(red) == {case} and 'observed' in red[case]


@pytest.mark.parametrize(('case', 'producer'), EVERY_CASE)
def test_a_case_expires_exactly_when_its_producer_says_so(run, case, producer):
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
def test_a_bound_result_counts_only_for_the_server_it_names(run, tested, problem):
    def change(document: dict) -> None:
        document['cases'][0]['tested'] = tested
    run.edit('other-conformance-suites', 'case-results.json', change)
    red = reasons_of_red_cases(run.verdict())
    assert set(red) == {'other-conformance'} and problem in red['other-conformance']


@pytest.mark.parametrize(('tested', 'status'), [(SERVER, gates.PROVEN), ({'serverDigest': 'sha256:' + 'f' * 64}, gates.RED), ({}, gates.RED)])
def test_a_result_that_expires_is_red_when_it_names_another_server(run, tested, status):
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


def test_evidence_from_the_moment_of_the_source_commit_counts_and_nothing_does_without_that_moment(run):
    run.source_committed_at = OBSERVED_AT
    assert run.verdict()['verdict'] == gates.PROVEN
    run.source_committed_at = None
    verdict = run.verdict()
    assert verdict['verdict'] == gates.RED and {item['status'] for item in verdict['gates']} == {gates.RED}


def test_every_verdict_says_which_model_the_evaluations_were_not_run_on(run):
    assert all(model in gates.render_markdown(run.verdict()) for model in gates.WAIVED_MODELS)
    assert any('count on opus only' in limit and 'sol was waived' in limit for limit in run.verdict()['limits'])


@pytest.mark.parametrize('spoil', [
    lambda document: document.update(waivers=[]), lambda document: document['cases'][0].update(acceptedRisk='known'),
    lambda document: document['cases'][0].update(problems=['a write was lost']),
    lambda document: document['cases'][0].update(refusedCalls=[CALL])],
    ids=['a waiver', 'an accepted risk', 'a pass with a problem', 'a pass with a refused call'])
def test_a_pass_that_says_more_than_a_pass_is_red(run, spoil):
    run.edit(SUITE, 'case-results.json', spoil)
    assert run.verdict()['verdict'] == gates.RED


PLAN_SPOILERS = {
    'the plan carries waivers': lambda plan: plan.update(waivers=[]),
    'a gate is optional': lambda plan: plan['gates'][0].update(optional=True),
    'a case is waived': lambda plan: plan['gates'][0]['cases'][0].update(waived='accepted'),
    'a producer is excused': lambda plan: plan['producers']['sdk-eval'].update(excused=True),
    'a gate is gone': lambda plan: plan['gates'].pop(),
    'a gate plans nothing': lambda plan: plan['gates'][0].update(cases=[]),
    'a case is planned twice': lambda plan: plan['gates'][0]['cases'].append(plan['gates'][1]['cases'][0]),
    'a producer is unknown': lambda plan: plan['gates'][0]['cases'][0].update(producer='nobody'),
    'a planned producer hides what is missing': lambda plan: plan['producers']['sdk-eval'].pop('missing'),
    'a built producer admits something is missing': lambda plan: plan['producers']['sdk-eval'].update(state='built'),
}


@pytest.mark.parametrize('spoil', PLAN_SPOILERS.values(), ids=PLAN_SPOILERS.keys())
def test_a_plan_that_could_hide_a_gate_is_refused(spoil):
    plan = copy.deepcopy(PLAN)
    spoil(plan)
    with pytest.raises(ValueError):
        gates.load_plan(json.dumps(plan).encode())


@pytest.fixture
def command(run, tmp_path, monkeypatch):
    """Judge the all-passing run through the command line, against a plan whose producers are all built."""
    plan, contract = tmp_path / 'plan.json', tmp_path / 'promise.json'
    locks, out = tmp_path / 'locks', tmp_path / 'verdict.json'
    plan.write_text(json.dumps(run.plan), encoding='utf-8')
    contract.write_text(json.dumps(run.release_promise), encoding='utf-8')
    lock = canonical_bytes(json.loads(LOCK) | {'gatePlanSha256': sha256(plan.read_bytes()),
                                               'releasePromiseSha256': sha256(contract.read_bytes())})
    locks.mkdir()
    (locks / 'candidate-lock.json').write_bytes(lock)
    (locks / 'platform-lock.json').write_bytes(LOCK_BYTES)
    for name, producer in run.plan['producers'].items():
        if producer['evidence'] == 'case-results':
            run.edit(name, 'case-results.json', lambda document: document.update(candidateLockSha256=sha256(lock)))
    today = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    for path in run.directory.rglob('*.json'):
        path.write_text(path.read_text(encoding='utf-8').replace(OBSERVED_AT, today), encoding='utf-8')
    monkeypatch.setenv('JOBS', json.dumps(run.jobs))
    monkeypatch.setenv('LIVE_AWS', 'true')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('RUN_URL', RUN_URL)
    earlier = tmp_path / 'earlier-verdicts.json'
    earlier.write_text('{"runs": [], "notCounted": [], "gaps": [], "sourceCommittedAt": "2026-12-01T00:00:00Z"}', encoding='utf-8')

    def judge(lock_sha256: str = sha256(lock)) -> tuple[int, dict]:
        code = gates.main(['--locks', str(locks), '--lock-sha256', lock_sha256, '--evidence', str(run.directory),
                           '--plan', str(plan), '--promise', str(contract), '--earlier', str(earlier), '--out', str(out)])
        return code, json.loads(out.read_text(encoding='utf-8'))

    judge.earlier = earlier
    judge.locks, judge.rules = locks, {'plan': plan, 'promise': contract}
    return judge


def test_the_command_succeeds_only_for_a_proven_candidate(command, monkeypatch):
    assert command()[0] == 0
    monkeypatch.setenv('LIVE_AWS', 'false')
    code, verdict = command()
    assert (code, verdict['verdict']) == (1, gates.NOT_PROVEN)


@pytest.mark.parametrize('attempt', ['2', '', None])
def test_a_rerun_is_red(command, monkeypatch, attempt):
    monkeypatch.delenv('GITHUB_RUN_ATTEMPT') if attempt is None else monkeypatch.setenv('GITHUB_RUN_ATTEMPT', attempt)
    code, verdict = command()
    assert (code, verdict['verdict']) == (1, gates.RED)


def test_a_lock_job_that_reported_nothing_is_red_for_every_gate(command):
    code, verdict = command('')
    assert (code, verdict['verdict']) == (1, gates.RED)
    assert [item['status'] for item in verdict['gates']] == [gates.RED] * len(gates.GATE_IDS)


@pytest.mark.parametrize('name', ['candidate-lock.json', 'platform-lock.json'])
@pytest.mark.parametrize('spoil', [Path.unlink, lambda path: path.write_text('{}')], ids=['missing', 'replaced'])
def test_a_missing_or_replaced_lock_is_red(command, name, spoil):
    spoil(command.locks / name)
    assert command()[1]['verdict'] == gates.RED


@pytest.mark.parametrize(('rules', 'swapped'), [('plan', PLAN), ('promise', PROMISE)])
def test_rules_swapped_after_the_lock_are_red(command, rules, swapped):
    command.rules[rules].write_text(json.dumps(swapped), encoding='utf-8')
    assert command()[1]['verdict'] == gates.RED


@pytest.mark.parametrize('content', [None, '', '{}', 'null', '[]', '{"runs": []}'])
def test_an_unknown_history_of_the_candidate_is_red(command, content):
    command.earlier.unlink() if content is None else command.earlier.write_text(content, encoding='utf-8')
    assert command()[1]['verdict'] == gates.RED


def test_the_command_reads_the_runs_that_do_not_count(command):
    idle = {'run': FAILED_RUN, 'actor': 'someone', 'reason': 'its inputs were refused'}
    command.earlier.write_text(json.dumps({'runs': [], 'notCounted': [idle], 'gaps': []}), encoding='utf-8')
    assert command()[1]['notCounted'] == [idle]


def test_unreadable_job_results_are_red(command, monkeypatch):
    monkeypatch.setenv('JOBS', '')
    assert command()[1]['verdict'] == gates.RED


def test_the_planned_cases_change_only_together_with_this_test():
    assert {item['id']: {case['id']: case['producer'] for case in item['cases']} for item in PLAN['gates']} == PLANNED_CASES


def test_every_live_failure_case_is_planned():
    missing = {case['id'] for gate in PLAN['gates'] for case in gate['cases'] if 'missing' in case}
    assert set(CASES) <= set(planned_cases(SUITE)) <= set(CASES) | missing


def test_every_promise_case_is_a_release_promise_row():
    promised = [case for name, producer in PLAN['producers'].items() if producer['evidence'].startswith('promise-')
                for case in planned_cases(name)]
    assert set(promised) == set(promise.ROW_IDS) - {'exploratory', 'security-open-high'}


def test_the_driver_runs_every_built_producer_and_judges_them_all():
    jobs = artifacts.load(DRIVER)['jobs']
    built = {name for name, producer in PLAN['producers'].items() if producer['state'] == gates.BUILT}
    assert built <= jobs.keys()
    assert set(jobs['verdict']['needs']) == jobs.keys() - {'verdict'}
    assert jobs['verdict']['if'] == 'always()'
    for name in built:
        assert (jobs[name].get('if') == LIVE_ONLY_ONCE) is PLAN['producers'][name]['liveAws']


@pytest.mark.parametrize('name', ['image-evidence', 'commit-evidence'])
def test_evidence_is_read_after_the_round_so_a_later_failure_counts(name):
    job = artifacts.load(DRIVER)['jobs'][name]
    assert 'candidate-round' in job['needs'] and job['if'] == "always() && needs.lock.result == 'success'"


def test_the_verdict_cannot_be_masked():
    judging = next(step for step in artifacts.load(DRIVER)['jobs']['verdict']['steps']
                   if 'release_gates.py' in step.get('run', ''))
    assert 'continue-on-error' not in judging and 'if' not in judging and '||' not in judging['run']


def test_the_driver_names_the_candidate_and_reads_its_earlier_runs_before_it_judges():
    driver = artifacts.load(DRIVER)
    assert '${{ fromJSON(inputs.candidate_lock).platformLockSha256 }}' in driver['run-name']
    assert "fromJSON(inputs.candidate_lock).components['honua-server'].artifacts.*.digest" in driver['run-name']
    assert "source ${{ fromJSON(inputs.candidate_lock).components['honua-server'].sourceRevision }}" in driver['run-name']
    assert driver['run-name'].startswith("Release gates ${{ inputs.live_aws && 'with live AWS' || 'without live AWS' }} ")
    assert 'driver_history.py named' in driver['jobs']['lock']['steps'][-2]['run']
    commands = [step.get('run', '') for step in driver['jobs']['verdict']['steps']]
    [reads], [judges] = ([index for index, command in enumerate(commands) if tool in command]
                         for tool in ('driver_history.py', 'release_gates.py'))
    assert reads < judges and '--earlier earlier-verdicts.json' in commands[judges]


def test_only_a_dispatch_starts_the_driver_and_live_aws_is_off_by_default():
    triggers = artifacts.triggers(artifacts.load(DRIVER))
    assert triggers.keys() == {'workflow_dispatch'}
    assert triggers['workflow_dispatch']['inputs']['live_aws']['default'] is False


def workflows_calling(name: str) -> set[str]:
    return {path.name for path in artifacts.WORKFLOWS.glob('*.yml')
            for job in artifacts.load(path)['jobs'].values() if job.get('uses', '').split('@')[0].endswith(f'/{name}')}


def test_no_pull_request_reaches_a_cloud_credential_through_the_driver():
    driver = artifacts.load(DRIVER)
    assert driver['permissions'] == {'contents': 'read'}
    with_token = {name for name, job in driver['jobs'].items() if 'id-token' in (job.get('permissions') or {})}
    assert with_token == {'candidate-round', 'parameter-packages'}
    assert driver['jobs']['parameter-packages'].get('if') == LIVE_ONLY_ONCE
    assert workflows_calling('candidate-round.yml') == {'release-gates.yml'}
    assert workflows_calling('parameter-packages.yml') == {'release-gates.yml'}


def test_every_job_of_the_round_that_assumes_a_role_uses_the_trunk_only_environment():
    called = [Path(job['uses']) for job in artifacts.load(artifacts.WORKFLOWS / 'candidate-round.yml')['jobs'].values()
              if 'uses' in job]
    for path in [Path('candidate-round.yml'), Path('parameter-packages.yml'), *called]:
        for name, job in artifacts.load(artifacts.WORKFLOWS / path.name)['jobs'].items():
            assumes_role = any(
                'role-to-assume' in (step.get('with') or {}) or step.get('uses') == './.github/actions/gate-roles'
                for step in job.get('steps') or []
            )
            if assumes_role:
                assert job.get('environment') == 'gate', f'{path.name}/{name}'


def test_parameter_packages_producer_is_built_and_wired_into_verdict():
    import parameter_packages as pp

    producer = PLAN['producers']['parameter-packages']
    assert producer == {'state': gates.BUILT, 'evidence': 'case-results', 'liveAws': True, 'expiresAfterDays': 7}
    verdict_steps = artifacts.load(DRIVER)['jobs']['verdict']['steps']
    downloads = [step['with'] for step in verdict_steps
                 if str(step.get('uses', '')).startswith('actions/download-artifact@')]
    assert {'name': 'parameter-packages', 'path': 'evidence/parameter-packages'} in downloads

    wf = artifacts.load(artifacts.WORKFLOWS / 'parameter-packages.yml')
    assert set(artifacts.triggers(wf)) == {'workflow_call'}
    install = wf['jobs']['install']
    assert install['strategy']['fail-fast'] is False
    assert install['strategy']['matrix']['package'] == [pkg.name for pkg in pp.load_canonical_packages()]
    assert install['timeout-minutes'] <= 75 and install['environment'] == 'gate'
    merge = wf['jobs']['merge']
    assert merge['if'] == 'always()' and set(merge['needs']) == {'preflight', 'install'}
    assert 'id-token' not in (merge.get('permissions') or {})
    uploads = [step['with'] for step in merge['steps']
               if str(step.get('uses', '')).startswith('actions/upload-artifact@')]
    assert any(item['name'] == 'parameter-packages' and item['path'] == 'case-results.json' for item in uploads)


def test_missing_condition_coverage_in_parameter_packages_fails_closed(run, tmp_path):
    import parameter_packages as pp
    from test_parameter_packages import make_env, make_fake_deps, make_lock_and_template, make_mini_packages

    lock_bytes, template_bytes = make_lock_and_template()
    env = make_env()
    packages = make_mini_packages()
    run_spec = pp.RunSpec(
        lock_bytes=lock_bytes, template_bytes=template_bytes,
        template_url='https://templates.example.test/deploy.yaml',
        cfn_role_arn='arn:aws:iam::000000000000:role/honua-gate-cfn',
        run_id='42', run_attempt='1', run_url=RUN_URL,
        journal_dir=tmp_path / 'journals', environ=env,
    )
    deps, created = make_fake_deps(template_bytes)
    passing = pp.run_parameter_packages(run_spec, deps, packages)
    assert passing['cases'][0]['status'] == pp.PASSED and len(created) == len(packages)

    run.lock = lock_bytes
    for name, producer in run.plan['producers'].items():
        if producer['evidence'] == 'case-results':
            run.edit(name, 'case-results.json', lambda doc: doc.update(candidateLockSha256=sha256(lock_bytes)))
    assert promise.instant(passing['cases'][0].pop('observedAt'))
    passing['cases'][0]['observedAt'] = OBSERVED_AT
    run.write('parameter-packages', 'case-results.json', passing)
    assert gate(run.verdict(), 'installs')['status'] == gates.PROVEN

    created.clear()
    incomplete = pp.run_parameter_packages(run_spec, deps, packages[:1])
    assert incomplete['cases'][0]['status'] == pp.FAILED
    assert 'Uncovered template condition branches' in incomplete['cases'][0]['detail']
    assert created == []
    run.write('parameter-packages', 'case-results.json', incomplete)
    assert gate(run.verdict(), 'installs')['status'] == gates.RED

    no_cognito = pp.run_parameter_packages(run_spec, deps, [p for p in packages if p.sign_in != 'Cognito'])
    assert no_cognito['cases'][0]['status'] == pp.FAILED
    assert 'default Cognito sign-in' in no_cognito['cases'][0]['detail']
    assert created == []
