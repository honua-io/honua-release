"""GA capability gate fails each GA capability that lacks its proof, and fails closed on bad input."""
import datetime as dt
import json
from pathlib import Path
import subprocess

import pytest
import yaml

import ga_capabilities as ga
import rc_gate_window as gate
import release_promise

ROOT = Path(__file__).resolve().parents[1]
NOW = dt.datetime.now(dt.timezone.utc)
FRESH = (NOW - dt.timedelta(days=2)).isoformat().replace('+00:00', 'Z')
STALE = (NOW - dt.timedelta(days=9)).isoformat().replace('+00:00', 'Z')
DIGEST, LOCK = 'sha256:' + 'b' * 64, 'sha256:' + 'c' * 64


def capability(key, category='Analytics', **overrides):
    entry = {'key': key, 'displayName': key, 'category': category, 'status': None,
             'provingTestCount': 8, 'maturity': {'implemented': 3}, 'noSurface': None,
             'cite': [], 'interop': []}
    entry.update(overrides)
    return entry


def lane(run_date, state='fresh'):
    return {'clientLane': 'js', 'protocol': 'wfs', 'freshness': {'state': state, 'runDate': run_date}}


def matrix(*entries):
    return {'schemaVersion': '1.2.0', 'capabilities': list(entries)}


def catalog(tests):
    return {'entries': [{'capability': key, 'proving_tests': names} for key, names in tests.items()]}


GOOD = {
    'analytics.h3': capability('analytics.h3'),
    'serve.wfs': capability('serve.wfs', 'Serve', interop=[lane(STALE), lane(FRESH)],
                            cite=[{'suite': 'WFS 2.0', 'passed': 9, 'total': 9, 'passRate': 100.0}]),
    'ai.spec-apply': capability('ai.spec-apply', 'AI'),
}
GOOD_TESTS = {
    'analytics.h3': ['H3Tests.Bins_ReturnCells', 'H3Tests.Bins_Anonymous_ReturnsUnauthorized'],
    'serve.wfs': ['WfsTests.Transaction_WithoutRole_IsForbidden', 'StudioTenantIsolationTests.Read_OtherTenant_Hidden'],
    'ai.spec-apply': ['SpecApplyTests.Turn_PromptInjection_IsRejected'],
}


GOOD_EVALUATIONS = {
    'promise:ai-build': {'status': 'PASS', 'observedAt': FRESH},
    'promise:ai-operate': {'status': 'PASS', 'observedAt': FRESH},
    'promise:ai-publish': {'status': 'PASS', 'observedAt': FRESH},
    'promise:ai-injection': {'status': 'PASS', 'observedAt': FRESH},
}


def evaluate(entries=None, tests=None, evaluations=None):
    entries = GOOD if entries is None else entries
    outcomes = GOOD_EVALUATIONS if evaluations is None else evaluations
    files = ga.CandidateFiles(matrix(*entries.values()), catalog(GOOD_TESTS if tests is None else tests), outcomes)
    return {result['key']: result for result in ga.evaluate(files, ga.load_ledger(), NOW)}


def test_shipped_ledger_is_valid_and_every_evaluation_resolves():
    ledger = ga.load_ledger()
    rows = ga.promise_rows()
    for key, refs in ledger['evaluations'].items():
        assert key.startswith('ai.'), key
        assert all(ga.evaluation_resolves(ref, rows) for ref in refs), key


def test_a_fully_proven_corpus_has_no_gaps():
    results = evaluate()
    assert {key: result['gaps'] for key, result in results.items()} == {key: {} for key in GOOD}
    assert results['serve.wfs']['protocolFacing'] and not results['analytics.h3']['protocolFacing']
    assert results['analytics.h3']['securityTests'] == 1


GAPS = [
    ('proving', {'analytics.h3': capability('analytics.h3', provingTestCount=4)}, None),
    *[('security', {'analytics.h3': capability('analytics.h3')}, {'analytics.h3': [name]})
      for name in ('H3Tests.Bins_ReturnCells', 'ServiceDependencyInjectionTests.Resolve_ReturnsService',
                   'DataStoreTests.BeginTransaction_UsesSnapshotIsolation', 'MapServerFaultIsolationTests.Fault_IsContained')],
    ('interop', {'serve.wfs': capability('serve.wfs', 'Serve', interop=[lane(STALE)])}, None),
    ('interop', {'serve.wfs': capability('serve.wfs', 'Serve')}, None),
    ('interop', {'analytics.h3': capability('analytics.h3', cite=[{'suite': 'X', 'passed': 1, 'total': 1, 'passRate': 100.0}])}, None),
    ('interop', {'serve.wfs': capability('serve.wfs', 'Serve', interop=[lane(None)])}, None),
    ('interop', {'serve.wfs': capability('serve.wfs', 'Serve', interop=[lane(FRESH, 'stale')])}, None),
    ('interop', {'serve.wfs': capability('serve.wfs', 'Serve', interop=[lane(FRESH.replace('Z', '+00:00'))])}, None),
    ('cite', {'serve.wfs': capability('serve.wfs', 'Serve', interop=[lane(FRESH)],
                                      cite=[{'suite': 'WFS 2.0', 'passRate': 99.3}])}, None),
    *[('cite', {'serve.wfs': capability('serve.wfs', 'Serve', interop=[lane(FRESH)],
                                        cite=[{'suite': 'WFS 2.0', 'passed': 9, 'total': 9, 'passRate': rate}])}, None)
      for rate in (float('nan'), float('inf'), 101.0, '100', None, True)],
    *[('cite', {'serve.wfs': capability('serve.wfs', 'Serve', interop=[lane(FRESH)],
                                        cite=[{'suite': 'WFS 2.0', 'passRate': 100.0, **counts}])}, None)
      for counts in ({'passed': 0, 'total': 100}, {'passed': 0, 'total': 0}, {}, {'passed': '9', 'total': 9})],
    ('evaluation', {'ai.unlisted': capability('ai.unlisted', 'AI')}, {'ai.unlisted': ['A.Forbidden']}),
]


@pytest.mark.parametrize('criterion,entries,tests', GAPS)
def test_each_missing_proof_fails_its_capability(criterion, entries, tests):
    results = evaluate(entries, tests)
    (result,) = results.values()
    assert criterion in result['gaps']
    assert ga.totals(ga.Verdict(list(results.values()), []))['capabilitiesFailing'] == 1


def test_a_broken_evaluation_reference_fails(monkeypatch):
    ledger = ga.load_ledger()
    ledger['evaluations']['ai.spec-apply'] = ['promise:ai-missing', 'path:../outside.json', 'path:nope.md']
    monkeypatch.setattr(ga, 'load_ledger', lambda: ledger)
    gap = evaluate()['ai.spec-apply']['gaps']['evaluation']
    assert 'promise:ai-missing' in gap and 'path:../outside.json' in gap and 'path:nope.md' in gap


def test_ai_capability_without_passing_evaluation_receipt_fails():
    files = ga.CandidateFiles(matrix(*GOOD.values()), catalog(GOOD_TESTS))
    results = {result['key']: result for result in ga.evaluate(files, ga.load_ledger(), NOW)}
    gap = results['ai.spec-apply']['gaps'].get('evaluation', '')
    assert 'promise:ai-publish' in gap and 'promise:ai-injection' in gap


@pytest.mark.parametrize('outcomes', [
    {'promise:ai-publish': {'status': 'PASS', 'observedAt': FRESH}},
    {'promise:ai-publish': {'status': 'PASS', 'observedAt': FRESH},
     'promise:ai-injection': {'status': 'FAIL', 'observedAt': FRESH}},
    {'promise:ai-publish': {'status': 'PASS', 'observedAt': STALE},
     'promise:ai-injection': {'status': 'PASS', 'observedAt': FRESH}},
    {'promise:ai-publish': {'status': 'PASS'},
     'promise:ai-injection': {'status': 'PASS', 'observedAt': FRESH}},
])
def test_ai_capability_fails_unless_every_named_evaluation_passed(outcomes):
    gap = evaluate(evaluations=outcomes)['ai.spec-apply']['gaps'].get('evaluation', '')
    assert gap.startswith('evaluation has no passing candidate receipt:')


@pytest.mark.parametrize('overrides', [{'status': 'preview'}, {'status': 'experimental'},
                                       {'status': 'internal'}, {'status': 'deferred'},
                                       {'status': 'roadmap'}, {'status': ' Experimental '},
                                       {'noSurface': {'reason': 'config-flag'}},
                                       {'maturity': {'experimental': 2}}])
def test_capabilities_outside_ga_are_not_judged(overrides):
    entries = {**GOOD, 'raster.x': capability('raster.x', provingTestCount=0, **overrides)}
    assert set(evaluate(entries)) == set(GOOD)


@pytest.mark.parametrize('malformed', [None, 'serve.x', {'key': 'serve.x', 'category': 'Serve'},
                                       {**capability('serve.x'), 'maturity': None},
                                       {**capability('serve.x'), 'maturity': {'implemented': '2'}},
                                       {k: v for k, v in capability('serve.x').items() if k != 'status'},
                                       {k: v for k, v in capability('serve.x').items() if k != 'key'},
                                       {k: v for k, v in capability('ai.x').items() if k != 'category'},
                                       {**capability('serve.x'), 'provingTestCount': None},
                                       {**capability('serve.x'), 'cite': None},
                                       {**capability('serve.x'), 'interop': ['js']},
                                       {**capability('serve.x'), 'noSurface': 0},
                                       {**capability('serve.x'), 'noSurface': {}},
                                       {**capability('serve.x'), 'noSurface': 'config-flag'},
                                       {**capability('serve.x'), 'status': False}])
def test_a_malformed_matrix_entry_fails_closed_beside_healthy_ones(malformed):
    with pytest.raises(ga.Unavailable, match='lack a well-formed'):
        ga.evaluate(ga.CandidateFiles({'capabilities': [*GOOD.values(), malformed]}, catalog(GOOD_TESTS)),
                    ga.load_ledger(), NOW)


@pytest.mark.parametrize('entry', [None, {'capability': 'serve.wfs'},
                                   {'capability': 'serve.wfs', 'proving_tests': {'Invented.Security.Test': False}},
                                   {'capability': 'serve.wfs', 'proving_tests': ['', 'A.Forbidden']},
                                   {'proving_tests': ['A.Forbidden']}])
def test_a_malformed_catalog_entry_fails_closed(entry):
    with pytest.raises(ga.Unavailable, match='feature catalog entries'):
        files = ga.CandidateFiles(matrix(*GOOD.values()), {'entries': [*catalog(GOOD_TESTS)['entries'], entry]})
        ga.evaluate(files, ga.load_ledger(), NOW)


def test_an_empty_ga_corpus_fails_closed():
    with pytest.raises(ga.Unavailable, match='vacuous'):
        evaluate({'raster.x': capability('raster.x', status='preview')})


def commit_tree(root, files):
    root.mkdir(parents=True)
    for name, document in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(document if isinstance(document, str) else json.dumps(document))
    git = ['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@example.test']
    subprocess.run([*git, 'init', '-q'], check=True)
    subprocess.run([*git, 'add', '-A'], check=True)
    subprocess.run([*git, 'commit', '-q', '-m', 'tree'], check=True)
    return subprocess.check_output([*git, 'rev-parse', 'HEAD'], text=True).strip()


def evaluation_receipt(candidate, row_id, observed_at=FRESH):
    return {
        'schema': 'honua.release-promise-receipt/v1', 'row': row_id, 'status': 'PASS',
        'serverSha': candidate.server_sha, 'imageDigest': candidate.server_digest,
        'platformLockDigest': candidate.platform_lock, 'observedAt': observed_at,
        'sourceObservedAt': observed_at, 'assertions': {'live': True},
    }


@pytest.fixture
def candidate_tree(monkeypatch, tmp_path):
    def build(entries=None, drop=(), skills=None):
        files = {ga.MATRIX: matrix(*(GOOD if entries is None else entries).values()),
                 ga.CATALOG: catalog(GOOD_TESTS),
                 **{f'skills/{name}/SKILL.md': text for name, text in (skills or {}).items()}}
        sha = commit_tree(tmp_path / 'server', {k: v for k, v in files.items() if k not in drop})
        candidate = gate.Candidate(sha, DIGEST, LOCK)
        receipts = tmp_path / 'receipts'
        receipts.mkdir()
        for row_id in ('ai-build', 'ai-operate', 'ai-publish', 'ai-injection'):
            (receipts / f'{row_id}.json').write_text(json.dumps(evaluation_receipt(candidate, row_id)))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
        monkeypatch.delenv('GH_TOKEN', raising=False)
        for name, value in (('SERVER_SHA', sha), ('SERVER_DIGEST', DIGEST), ('LOCK_DIGEST', LOCK),
                            ('SERVER_CHECKOUT', 'server'), ('EVALUATION_RECEIPTS_DIR', str(receipts))):
            monkeypatch.setenv(name, value)
        return candidate
    return build


def accepted_by_contract(receipt):
    row = next(row for row in release_promise.load_contract() if row['id'] == ga.ROW)
    stamp = lambda value: value.isoformat().replace('+00:00', 'Z')
    now = dt.datetime.now(dt.timezone.utc)
    run = {'run_started_at': stamp(now - dt.timedelta(minutes=1)), 'updated_at': stamp(now)}
    return release_promise._receipt_valid(receipt, row, (gate.Candidate(
        receipt['serverSha'], DIGEST, LOCK), now, run))


def test_proven_candidate_writes_a_receipt_the_contract_accepts(candidate_tree):
    candidate = candidate_tree()
    assert ga.main([]) == 0
    receipt = json.loads(ga.RECEIPT.read_text())
    assert receipt['status'] == 'PASS' and receipt['serverSha'] == candidate.server_sha
    assert receipt['assertions']['capabilitiesFailing'] == 0
    assert receipt['assertions']['gaCapabilities'] == 3
    assert receipt['assertions']['shippedSkills'] == 0 and receipt['assertions']['skillsFailing'] == 0
    assert receipt['sourceObservedAt'] == FRESH
    assert accepted_by_contract(receipt)
    report = json.loads(ga.REPORT.read_text())
    assert report['serverSha'] == candidate.server_sha and len(report['capabilities']) == 3


def test_admission_refuses_interop_evidence_that_expired_after_the_receipt(candidate_tree):
    candidate_tree()
    assert ga.main([]) == 0
    receipt = json.loads(ga.RECEIPT.read_text())
    receipt['sourceObservedAt'] = STALE
    assert not accepted_by_contract(receipt)
    del receipt['sourceObservedAt']
    assert not accepted_by_contract(receipt)


def test_unproven_candidate_writes_a_failing_receipt_the_contract_refuses(candidate_tree):
    candidate_tree({**GOOD, 'serve.wms': capability('serve.wms', 'Serve')})
    assert ga.main([]) == 1
    receipt = json.loads(ga.RECEIPT.read_text())
    assert receipt['status'] == 'FAIL' and receipt['assertions']['capabilitiesFailing'] == 1
    assert any(finding.startswith('serve.wms: security:') for finding in receipt['findings'])
    assert not accepted_by_contract(receipt)


def test_diagnostic_run_reports_without_a_receipt(candidate_tree, monkeypatch, tmp_path):
    candidate_tree()
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    assert ga.main(['--diagnostic']) == 0
    assert not ga.RECEIPT.exists() and ga.REPORT.exists()
    assert '0 of 3 GA capabilities lack proof' in summary.read_text()
    monkeypatch.delenv('SERVER_SHA')
    summary.write_text('')
    assert ga.main(['--diagnostic']) == 1
    assert not ga.RECEIPT.exists() and ga.REPORT.exists()
    assert '1 of 3 GA capabilities lack proof' in summary.read_text()


def test_candidate_without_evaluation_receipts_writes_a_failing_receipt(candidate_tree, monkeypatch):
    candidate_tree()
    monkeypatch.delenv('EVALUATION_RECEIPTS_DIR')
    assert ga.main([]) == 1
    receipt = json.loads(ga.RECEIPT.read_text())
    assert receipt['status'] == 'FAIL' and receipt['assertions']['missingEvaluation'] == 1
    assert any(finding.startswith('ai.spec-apply: evaluation:') for finding in receipt['findings'])
    assert not accepted_by_contract(receipt)


@pytest.mark.parametrize('breakage', ['identity', 'matrix', 'catalog', 'checkout'])
def test_missing_inputs_fail_closed_without_a_receipt(candidate_tree, monkeypatch, breakage):
    drop = {'matrix': (ga.MATRIX,), 'catalog': (ga.CATALOG,)}.get(breakage, ())
    candidate_tree(drop=drop)
    if breakage == 'identity':
        monkeypatch.delenv('LOCK_DIGEST')
    if breakage == 'checkout':
        monkeypatch.setenv('SERVER_SHA', 'd' * 40)
    assert ga.main([]) == 1
    assert not ga.RECEIPT.exists()


def test_ledger_with_an_exemption_list_is_refused(tmp_path):
    ledger = json.loads(ga.LEDGER.read_text())
    ledger['exempt'] = ['serve.wms']
    path = tmp_path / 'ledger.json'
    path.write_text(json.dumps(ledger))
    with pytest.raises(ga.Unavailable, match='keys must be exactly'):
        ga.load_ledger(path)


def test_workflow_fetches_the_candidate_and_uploads_the_contract_receipt():
    workflow = yaml.safe_load((ROOT / '.github/workflows/gate-ga-capabilities.yml').read_text())
    assert workflow['permissions']['actions'] == 'read'
    job = workflow['jobs']['capabilities']
    assert "github.ref == 'refs/heads/trunk'" in job['if']
    steps = job['steps']
    assert any('compare/${SERVER_SHA}...trunk' in step.get('run', '') for step in steps)
    gate_step = next(step for step in steps if step.get('run') == 'python tools/ga_capabilities.py')
    assert gate_step['env']['GH_TOKEN'] == '${{ github.token }}'
    uploads = [step['with'] for step in steps if 'upload-artifact' in step.get('uses', '')]
    assert {'name': 'release-promise-receipts', 'path': ga.RECEIPT.name} == {
        key: uploads[0][key] for key in ('name', 'path')}


SKILL_STAMP = (NOW - dt.timedelta(days=3)).isoformat().replace('+00:00', 'Z')


def record_skill_result(monkeypatch, tmp_path, digest):
    name = 'honua-ops'
    arms = {'withSkill': {'runs': 3, 'successes': 3, 'medianSeconds': 200, 'medianToolCalls': 20},
            'withoutSkill': {'runs': 3, 'successes': 2, 'medianSeconds': 300, 'medianToolCalls': 30}}
    result = {'schema': 'honua.skill-eval/v1', 'skill': name, 'skillTreeSha256': digest,
              'serverSha': 'e' * 40, 'observedAt': SKILL_STAMP, 'evidence': 'https://example.test/run',
              'models': {'opus': arms, 'sol': arms}}
    results = tmp_path / 'release' / 'certification/skill-evals'
    results.mkdir(parents=True)
    (results / f'{name}.json').write_text(json.dumps(result))
    monkeypatch.setattr(ga, 'ROOT', tmp_path / 'release')


def test_a_shipped_skill_without_a_passing_evaluation_fails_the_receipt(candidate_tree):
    candidate_tree(skills={'honua-ops': '# ops'})
    assert ga.main([]) == 1
    receipt = json.loads(ga.RECEIPT.read_text())
    assert receipt['status'] == 'FAIL' and receipt['assertions']['capabilitiesFailing'] == 0
    assert receipt['assertions']['shippedSkills'] == 1 and receipt['assertions']['skillsFailing'] == 1
    assert receipt['findings'] == ['skill honua-ops: no with/without evaluation result recorded']
    assert not accepted_by_contract(receipt)


def test_a_shipped_skill_with_a_passing_evaluation_of_its_content_passes(candidate_tree, monkeypatch, tmp_path):
    candidate_tree(skills={'honua-ops': '# ops'})
    digest = ga.skill_evals.tree_digest(tmp_path / 'server', 'honua-ops')
    record_skill_result(monkeypatch, tmp_path, digest)
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(tmp_path / 'summary.md'))
    assert ga.main([]) == 0
    receipt = json.loads(ga.RECEIPT.read_text())
    assert receipt['assertions']['skillsFailing'] == 0 and accepted_by_contract(receipt)
    assert receipt['sourceObservedAt'] == min(FRESH, SKILL_STAMP)
    assert json.loads(ga.REPORT.read_text())['skills'][0]['gap'] is None
    assert '0 of 1 shipped skills lack' in (tmp_path / 'summary.md').read_text()


def test_a_skill_evaluation_of_older_skill_content_fails(candidate_tree, monkeypatch, tmp_path):
    candidate_tree(skills={'honua-ops': '# ops, rewritten'})
    record_skill_result(monkeypatch, tmp_path, 'sha256:' + '0' * 64)
    assert ga.main([]) == 1
    (finding,) = json.loads(ga.RECEIPT.read_text())['findings']
    assert finding.startswith('skill honua-ops: evaluation ran against other skill content')


def test_ledger_with_a_malformed_skill_policy_is_refused(tmp_path):
    ledger = json.loads(ga.LEDGER.read_text())
    ledger['skillEvaluations']['minRunsPerArm'] = 0
    path = tmp_path / 'ledger.json'
    path.write_text(json.dumps(ledger))
    with pytest.raises(ga.Unavailable, match='minRunsPerArm'):
        ga.load_ledger(path)
