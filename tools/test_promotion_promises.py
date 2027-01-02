"""Promotion enforces release promise v2 on the lock its producers tested."""
import copy
import datetime as dt
import json
from pathlib import Path

import pytest
import yaml

import check_promotion_readiness as readiness
import fetch_promotion_evidence as fetcher
import promotion_promises as promotion
import rc_gate_window as window
import planned_testers
import release_promise_v2 as promise
from test_release_promise_v2 import LOCK, LOCK_BYTES, history, receipt, run

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
FOUNDER = 'mikemcdougall'
QUALIFIED = promise.Candidate.from_lock(LOCK_BYTES)
PUBLISHED = {**LOCK, 'evidence': {'notes': 'post-gate reference'}}
PUBLISHED_ID = promise.candidate_id(json.dumps(PUBLISHED).encode())


def ago(minutes):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%SZ')


def gate_run(run_id, minutes=10, **changes):
    return {'id': run_id, 'status': 'completed', 'conclusion': 'failure', 'event': 'workflow_dispatch',
            'head_branch': 'trunk', 'path': f'.github/workflows/{window.PROMISE_GATE}', 'created_at': ago(minutes),
            'run_started_at': ago(minutes), 'updated_at': ago(minutes - 1),
            'head_repository': {'full_name': promotion.REPO}, 'display_title': f'Release promise {QUALIFIED.id}',
            'actor': {'login': FOUNDER}, 'triggering_actor': {'login': FOUNDER}, **changes}


def gate_report(candidate_id=QUALIFIED.id, **changes):
    attested = receipt(promise.SECURITY_SUMMARY_ROW, observedAt=ago(20), **changes)
    return {'candidateId': candidate_id, 'rows': [{'id': promise.SECURITY_SUMMARY_ROW, 'receipt': attested}]}


class Promotion:
    """One certified bundle, the producers' receipts and the gate-release-promise history."""

    def __init__(self, tmp_path, monkeypatch):
        self.root, self.out = tmp_path / 'train', tmp_path / 'report.json'
        self.root.mkdir()
        self.write('qualification-lock.json', LOCK_BYTES)
        self.write('platform-lock.json', json.dumps(PUBLISHED).encode())
        self.history, self.reports, self.receipt_candidate = [gate_run(1)], {1: gate_report()}, QUALIFIED.id
        contract = copy.deepcopy(promise.load_contract())
        for row in contract['rows']:
            row['producer']['state'] = 'built'
        contract[planned_testers.FIELD] = []
        built = tmp_path / 'contract.json'
        built.write_text(json.dumps(contract))
        monkeypatch.setattr(promise, 'CONTRACT', built)
        monkeypatch.setenv('GH_TOKEN', 'test-token')
        monkeypatch.setattr(window, 'fetch_promise_records', self.records)
        monkeypatch.setattr(window.tester_check, 'blocking_limits', lambda *_: ())
        monkeypatch.setattr(window.accepted_exceptions, 'blocking_limits', lambda *_: ())
        monkeypatch.setattr(window, '_completed_history', lambda *_: (self.history, True))
        monkeypatch.setattr(window, '_promise_receipt', lambda source, run_id, token: self.reports.get(run_id))

    def write(self, name, content):
        (self.root / name).write_bytes(content)

    def records(self, contract, token, admission):
        records = {}
        for row in contract['rows']:
            if row['id'] == promise.SECURITY_SUMMARY_ROW:
                continue
            produced = receipt(row['id'], candidateId=self.receipt_candidate, observedAt=ago(30))
            records[row['id']] = {workflow: history(row['id'], [run(
                row['id'], workflow, receipt=produced, run_started_at=ago(60), created_at=ago(60), updated_at=ago(5),
                display_title=f'run {self.receipt_candidate}', head_sha=admission.candidate.server_sha)]) for workflow in row['producer']['workflows']}
        return records

    def enforce(self):
        return promotion.main(['--train-root', str(self.root), '--out', str(self.out),
                               '--markdown', str(self.out.with_suffix('.md')),
                               '--github-output', str(self.out.with_suffix('.out'))])

    def red(self):
        return json.loads(self.out.read_text())['red']


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    return Promotion(tmp_path, monkeypatch)


def test_nothing_is_promoted_until_the_list_of_testers_is_checked(bundle, monkeypatch):
    monkeypatch.setattr(window.tester_check, 'blocking_limits', lambda *_: (promise.UNCHECKED_TESTERS,))
    assert bundle.enforce() == 1 and bundle.red() == []
    assert promise.UNCHECKED_TESTERS in bundle.out.with_suffix('.md').read_text()


def test_nothing_is_promoted_while_a_tester_waits_for_its_case(bundle, capsys):
    contract = json.loads(promise.CONTRACT.read_text())
    contract[planned_testers.FIELD] = [{'repo': 'honua-io/honua-server', 'workflow': 'rollback-certification.yml', 'case': 'upgrade-good-schema'}]
    promise.CONTRACT.write_text(json.dumps(contract))
    assert bundle.enforce() == 1 and bundle.red() == []
    assert 'the failures of 1 workflows are not read until their cases of the gate plan are built: rollback-certification.yml' in capsys.readouterr().err


def test_nothing_is_promoted_while_an_accepted_finding_is_hidden_and_the_error_says_so(bundle, monkeypatch, capsys):
    monkeypatch.setattr(window.accepted_exceptions, 'blocking_limits', lambda *_: ('accepted-risk exceptions in use: 5',))
    assert bundle.enforce() == 1 and bundle.red() == []
    assert 'red: none; blocking limits: accepted-risk exceptions in use: 5' in capsys.readouterr().err


def test_receipts_on_the_qualification_lock_admit_the_published_lock(bundle):
    assert PUBLISHED_ID != QUALIFIED.id
    assert bundle.enforce() == 0
    assert bundle.out.with_suffix('.out').read_text().splitlines() == [
        f'candidate_id={QUALIFIED.id}', f'server_sha={QUALIFIED.server_sha}',
        f"server_digest={QUALIFIED.identities['serverDigest']}"]


def test_receipts_that_name_the_published_lock_are_refused(bundle):
    bundle.receipt_candidate = PUBLISHED_ID
    assert bundle.enforce() == 1
    assert 'install' in bundle.red() and not bundle.out.with_suffix('.out').exists()


@pytest.mark.parametrize('change', [
    lambda lock: lock['components']['honua-server']['artifacts'][0].update(digest='sha256:' + '9' * 64),
    lambda lock: lock['components']['honua-server']['source'].update(revision='9' * 40),
    lambda lock: lock['installer'].update(revision='9' * 40),
    lambda lock: lock['components']['honua-sdk-js']['artifacts'][0].update(version='9.9.9'),
])
def test_a_published_lock_with_other_identities_is_refused(bundle, change):
    published = copy.deepcopy(PUBLISHED)
    change(published)
    bundle.write('platform-lock.json', json.dumps(published).encode())
    assert bundle.enforce() == 2 and not bundle.out.exists()


def test_a_bundle_without_a_qualification_lock_is_refused(bundle):
    (bundle.root / 'qualification-lock.json').unlink()
    assert bundle.enforce() == 2


@pytest.mark.parametrize('history, reports', [
    ([], {}),
    ([gate_run(1, actor={'login': 'someone'})], {1: gate_report()}),
    ([gate_run(1, triggering_actor={'login': 'someone'})], {1: gate_report()}),
    ([gate_run(1, head_branch='topic')], {1: gate_report()}),
    ([gate_run(1, display_title=f'Release promise {PUBLISHED_ID}')], {1: gate_report()}),
    ([gate_run(1)], {1: gate_report(PUBLISHED_ID)}),
    ([gate_run(1)], {1: gate_report(openHighFindings=1)}),
    ([gate_run(1)], {1: gate_report(candidateId=PUBLISHED_ID)}),
    ([gate_run(1)], {}),
    ([gate_run(2, minutes=5), gate_run(1, minutes=50)], {1: gate_report(), 2: gate_report(openHighFindings=2)}),
], ids=['none', 'dispatched-by-other', 're-run-by-other', 'branch', 'other-candidate', 'other-report', 'open-findings',
        'other-receipt', 'no-report', 'newest-decides'])
def test_the_open_high_row_needs_the_founders_newest_receipt_for_this_candidate(bundle, history, reports):
    bundle.history, bundle.reports = history, reports
    assert bundle.enforce() == 1
    assert bundle.red() == [promise.SECURITY_SUMMARY_ROW]


def test_a_later_re_run_of_an_earlier_dispatch_replaces_the_newer_dispatch(bundle):
    rerun = gate_run(1, minutes=50, run_started_at=ago(3), updated_at=ago(2))
    bundle.history, bundle.reports = [gate_run(2, minutes=10), rerun], {1: gate_report(openHighFindings=2), 2: gate_report()}
    assert bundle.enforce() == 1
    assert bundle.red() == [promise.SECURITY_SUMMARY_ROW]


def test_a_dispatch_before_the_window_counts_when_it_was_re_run_inside_it(bundle):
    days = window.evidence_age.longest_days(promise.load_contract()) + 1
    bundle.history = [gate_run(1, minutes=days * 24 * 60, run_started_at=ago(10), updated_at=ago(9))]
    assert bundle.enforce() == 0
    bundle.history = [gate_run(1, minutes=days * 24 * 60)]
    assert bundle.enforce() == 1


@pytest.mark.parametrize('second', [
    lambda first: {'run_started_at': first['run_started_at'], 'updated_at': first['updated_at']},
    lambda first: {'run_started_at': ago(120), 'updated_at': first['updated_at']},
    lambda first: {'run_started_at': None},
    lambda first: {'updated_at': 'yesterday'},
], ids=['tie', 'overlap', 'no-start', 'invalid-update'])
def test_an_unknown_execution_order_supplies_no_summary(bundle, second):
    first = gate_run(1)
    bundle.history, bundle.reports = [first, gate_run(2, minutes=30, **second(first))], {1: gate_report(), 2: gate_report()}
    assert bundle.enforce() == 1
    assert bundle.red() == [promise.SECURITY_SUMMARY_ROW]


def test_another_operators_later_run_does_not_replace_the_founders(bundle):
    bundle.history.insert(0, gate_run(2, minutes=5, actor={'login': 'someone'}))
    assert bundle.enforce() == 0


def test_the_gate_report_retains_only_the_receipts_public_fields():
    supplied = {**receipt(promise.SECURITY_SUMMARY_ROW, observedAt=ago(5)), 'note': 'private'}
    row = next(item for item in promise.load_contract()['rows'] if item['id'] == promise.SECURITY_SUMMARY_ROW)
    admission = promise.Admission(QUALIFIED, dt.datetime.now(dt.timezone.utc), dt.timedelta(days=7), blocking_limits=())
    result = promise.evaluate_row(row, {promise.MANIFEST_INPUT: {'actor': FOUNDER, 'receipt': supplied}}, admission)
    assert result['status'] == 'PASS' and 'note' not in result['receipt']
    assert promise.receipt_problem(result['receipt'], row, QUALIFIED) is None


def test_promote_enforces_the_contract_before_it_checks_out_the_candidate():
    steps = yaml.safe_load((WORKFLOWS / 'promote.yml').read_text())['jobs']['promote']['steps']
    position = {step.get('id') or step.get('name'): index for index, step in enumerate(steps)}
    enforced = steps[position['promises']]
    checkout = next(index for index, step in enumerate(steps)
                    if (step.get('with') or {}).get('ref') == '${{ steps.train.outputs.source_sha }}')
    assert position['promises'] < position['Compile and verify GA AI guardrails compliance pack'] < checkout
    assert 'if' not in enforced and 'continue-on-error' not in enforced
    assert '--train-root "promotion-evidence/trains/$RC_RUN_ID"' in enforced['run']
    compliance = steps[position['Compile and verify GA AI guardrails compliance pack']]
    assert compliance['env']['CANDIDATE_ID'] == '${{ steps.promises.outputs.candidate_id }}'
    assert not any('tools/release_promise.py' in step.get('run', '') for step in steps)
    assert 'ga-promise-report.md' in steps[position['finalize']]['run']


PLANNED_ROWS = {'install', 'journey-installed', 'clients-through-waf', 'runs-itself', 'live-regression', 'exploratory'}


def test_every_required_class_has_a_producer():
    assert set(readiness.EVIDENCE_CLASSES) == set(fetcher.RECEIPT_PRODUCERS)
    for name, (workflows, _) in fetcher.RECEIPT_PRODUCERS.items():
        uploaded = [path for path in workflows
                    if f'name: promotion-receipt-{name}\n' in (ROOT / path).read_text(encoding='utf-8')]
        assert uploaded, name


def test_every_contract_row_is_built_or_a_known_gap():
    rows = promise.load_contract()['rows']
    assert {row['id'] for row in rows if row['producer']['state'] != 'built'} == PLANNED_ROWS
    for row in rows:
        if row['producer'].get('repo') == promotion.REPO:
            assert all((WORKFLOWS / name).is_file() for name in row['producer']['workflows']), row['id']
