"""Candidate evaluation receipt collection fails closed on missing, stale, or mismatched proof."""
import datetime as dt
import json
from pathlib import Path

import pytest

import ga_capabilities as ga
import release_promise
from test_ga_capabilities import (  # noqa: F401
    DIGEST, FRESH, LOCK, NOW, STALE, accepted_by_contract, candidate_tree, evaluation_receipt,
)

OLDER_FRESH = (NOW - dt.timedelta(days=4)).isoformat().replace('+00:00', 'Z')
FUTURE = (NOW + dt.timedelta(hours=2)).isoformat().replace('+00:00', 'Z')


@pytest.mark.parametrize('mutation', [
    {'status': 'FAIL'},
    {'serverSha': '0' * 40},
    {'imageDigest': 'sha256:' + '0' * 64},
    {'platformLockDigest': 'sha256:' + '0' * 64},
    {'assertions': {'live': False}},
    {'certifyingScope': False},
    {'requestedScope': {'target': 'smoke'}},
    {'certifying': False},
    {'observedAt': STALE},
    {'observedAt': FUTURE},
    {'sourceObservedAt': STALE},
    {'sourceObservedAt': None},
    {'row': 'ai-build'},
])
def test_nonpassing_or_mismatched_local_receipt_fails_ai_capability(candidate_tree, mutation):
    candidate = candidate_tree()
    doc = {**evaluation_receipt(candidate, 'ai-publish'), **mutation}
    (Path.cwd() / 'receipts' / 'ai-publish.json').write_text(json.dumps(doc))
    assert ga.main([]) == 1
    receipt = json.loads(ga.RECEIPT.read_text())
    assert receipt['status'] == 'FAIL' and receipt['assertions']['missingEvaluation'] == 1
    assert any(finding.startswith('ai.spec-apply: evaluation:') for finding in receipt['findings'])
    assert not accepted_by_contract(receipt)


def test_malformed_local_receipt_json_fails_ai_capability(candidate_tree):
    candidate_tree()
    (Path.cwd() / 'receipts' / 'ai-publish.json').write_text('{not-json')
    assert ga.main([]) == 1
    receipt = json.loads(ga.RECEIPT.read_text())
    assert receipt['status'] == 'FAIL' and receipt['assertions']['missingEvaluation'] == 1


def test_missing_receipts_dir_fails_closed_without_a_receipt(candidate_tree):
    candidate_tree()
    assert ga.main(['--receipts-dir', str(Path.cwd() / 'missing-dir')]) == 1
    assert not ga.RECEIPT.exists()


def test_evaluation_receipt_age_propagates_to_source_observed_at(candidate_tree):
    candidate = candidate_tree()
    doc = evaluation_receipt(candidate, 'ai-publish', observed_at=OLDER_FRESH)
    (Path.cwd() / 'receipts' / 'ai-publish.json').write_text(json.dumps(doc))
    assert ga.main([]) == 0
    receipt = json.loads(ga.RECEIPT.read_text())
    assert receipt['sourceObservedAt'] == OLDER_FRESH
    assert accepted_by_contract(receipt)


def _github_run(row, conclusion, reports):
    return {
        'id': 42, 'status': 'completed', 'conclusion': conclusion,
        'head_branch': 'trunk', 'event': 'workflow_dispatch',
        'path': f".github/workflows/{row['workflow']}",
        'run_started_at': FRESH, 'updated_at': FRESH, 'reports': reports,
    }


def test_github_actions_collection_accepts_passing_and_rejects_failing_runs(candidate_tree, monkeypatch):
    candidate = candidate_tree()
    monkeypatch.delenv('EVALUATION_RECEIPTS_DIR')
    monkeypatch.setenv('GH_TOKEN', 'test-token')

    def collect_passing(rows, token, now):
        assert token == 'test-token' and now
        return {row['id']: [_github_run(row, 'success', [evaluation_receipt(candidate, row['id'])])]
                for row in rows}

    monkeypatch.setattr(release_promise, 'collect', collect_passing)
    assert ga.main([]) == 0
    assert accepted_by_contract(json.loads(ga.RECEIPT.read_text()))

    monkeypatch.setattr(release_promise, 'collect',
                        lambda rows, token, now: {row['id']: [_github_run(row, 'failure', [])] for row in rows})
    assert ga.main([]) == 1
    assert json.loads(ga.RECEIPT.read_text())['assertions']['missingEvaluation'] == 1


@pytest.mark.parametrize('case', [
    ('# not a receipt', 1),
    ({'schema': 'honua.release-promise-receipt/v1', 'status': 'FAIL'}, 1),
    ({'schema': 'honua.release-promise-receipt/v1', 'status': 'PASS', 'serverSha': '0' * 40,
      'imageDigest': DIGEST, 'platformLockDigest': LOCK, 'observedAt': FRESH}, 1),
    ({'schema': 'honua.release-promise-receipt/v1', 'status': 'PASS',
      'imageDigest': DIGEST, 'platformLockDigest': LOCK, 'observedAt': STALE}, 1),
    ({'schema': 'honua.release-promise-receipt/v1', 'status': 'PASS',
      'imageDigest': DIGEST, 'platformLockDigest': LOCK, 'observedAt': FRESH,
      'sourceObservedAt': STALE}, 1),
    ({'schema': 'honua.release-promise-receipt/v1', 'status': 'PASS',
      'imageDigest': DIGEST, 'platformLockDigest': LOCK, 'observedAt': OLDER_FRESH}, 0),
])
def test_path_evaluation_reference_requires_a_passing_candidate_receipt(candidate_tree, monkeypatch, case):
    payload, expected_exit = case
    candidate = candidate_tree()
    repo_root = Path.cwd() / 'release-repo'
    eval_file = repo_root / 'certification/evals/spec-apply.json'
    eval_file.parent.mkdir(parents=True)
    text = json.dumps({'serverSha': candidate.server_sha, **payload}) if isinstance(payload, dict) else payload
    eval_file.write_text(text)
    ledger = ga.load_ledger()
    ledger['evaluations']['ai.spec-apply'] = ['path:certification/evals/spec-apply.json']
    monkeypatch.setattr(ga, 'ROOT', repo_root)
    monkeypatch.setattr(ga, 'load_ledger', lambda: ledger)
    assert ga.main([]) == expected_exit
    receipt = json.loads(ga.RECEIPT.read_text())
    if expected_exit == 0:
        assert receipt['status'] == 'PASS' and receipt['sourceObservedAt'] == OLDER_FRESH
    else:
        assert receipt['status'] == 'FAIL' and receipt['assertions']['missingEvaluation'] == 1
