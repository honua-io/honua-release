"""A report bound to a candidate lock becomes evidence only for that candidate and the approved plan."""
import json
import shutil

import pytest

from ai_journey_eval.__main__ import TASK_SETS, main
from ai_journey_eval.agents import AGENTS
from ai_journey_eval.journey import ARMS, WITH_SKILL
from ai_journey_eval.pass_rule import OTHER_CODE, SHARED_RULE, rule_code_digest
from candidate_lock_file import sha256
import release_gates as gates

LOCK_TEMPLATE_SHA = 'sha256:' + '1' * 64
LOCK_IMAGE_DIGEST = 'sha256:' + '2' * 64
LOCK_AMD64_DIGEST = 'sha256:' + '3' * 64
LOCK_ARM64_DIGEST = 'sha256:' + '4' * 64
SKILL_SHA = 'sha256:' + '5' * 64
RUN_URL = 'https://github.com/honua-io/honua-release/actions/runs/123456'
APPROVED_MODELS = {name: agent.model for name, agent in AGENTS.items()}
VALID_LOCK_ARGS = ('--skill-sha256', SKILL_SHA, '--evidence-url', RUN_URL)


def _shipped(task_set):
    return sha256((TASK_SETS / task_set).read_bytes())


def _write_lock(tmp_path):
    lock = {
        'schema': 'honua.candidate-lock/v1',
        'previousRelease': None,
        'installer': {
            'package': {'templateSha256': LOCK_TEMPLATE_SHA},
        },
        'components': {
            'honua-server': {
                'artifacts': [{
                    'kind': 'image',
                    'coordinate': 'ghcr.io/honua-io/honua-server',
                    'digest': LOCK_IMAGE_DIGEST,
                    'platformDigests': {'amd64': LOCK_AMD64_DIGEST, 'arm64': LOCK_ARM64_DIGEST},
                }],
            },
        },
    }
    raw = (json.dumps(lock, indent=2, sort_keys=True) + '\n').encode('utf-8')
    path = tmp_path / 'candidate-lock.json'
    path.write_bytes(raw)
    return path, sha256(raw)


def _write_approved_run(tmp_path, name, models=None, **changes):
    model_map = APPROVED_MODELS if models is None else models
    planned = [{'model': model, 'arm': arm, 'task': f'task-{task}', 'run': run}
               for model in model_map for arm in ARMS for task in range(15) for run in range(1, 6)]
    directory = tmp_path / name
    for index, trial in enumerate(planned):
        (directory / f'trials/{index}').mkdir(parents=True)
        sentences = 3 if trial['arm'] == WITH_SKILL else 5
        (directory / f'trials/{index}/trial.json').write_text(json.dumps(
            trial | {'status': 'scored', 'success': True, 'sentencesToDone': sentences, 'seconds': 1.0}))
    header = {
        'passRule': SHARED_RULE.declared(),
        'passRuleSha256': rule_code_digest(),
        'taskSetSha256': _shipped('install-parameters.yaml'),
        'templateSha256': LOCK_TEMPLATE_SHA,
        'scorerSha256': 'c',
        'answerContract': 'a',
        'serverImage': '',
        'models': model_map,
        'cliVersions': {'claude': '1', 'codex': '1'},
        'skillSha256': SKILL_SHA,
        'planned': planned,
    } | changes
    (directory / 'campaign.json').write_text(json.dumps(header))
    return directory


def test_lock_bound_report_writes_gate_accepted_case_results(tmp_path):
    lock_path, lock_sha = _write_lock(tmp_path)
    run_dir = _write_approved_run(tmp_path, 'approved-install')
    code = main(['report', str(run_dir), '--lock', str(lock_path), *VALID_LOCK_ARGS])
    assert code == 0
    results = json.loads((run_dir / 'case-results.json').read_text(encoding='utf-8'))
    assert results == {
        'schema': 'honua.gate-case-results/v1',
        'producer': 'agent-evals',
        'candidateLockSha256': lock_sha,
        'cases': [{'id': 'install-parameters-eval', 'status': 'passed', 'detail': '', 'evidence': RUN_URL}],
    }
    evidence_dir = tmp_path / 'evidence'
    (evidence_dir / 'agent-evals').mkdir(parents=True)
    shutil.copy2(run_dir / 'case-results.json', evidence_dir / 'agent-evals/case-results.json')
    released = gates.Round(lock_path.read_bytes(), b'{}', {}, {'agent-evals': {'result': 'success'}},
                           evidence_dir, False, RUN_URL)
    question = gates.Question('install-parameters-eval', 'agent-evals', frozenset({'install-parameters-eval'}))
    assert gates._case_results(question, released) == gates.CaseEvidence(None, [RUN_URL])


@pytest.mark.parametrize('label, models, changes, extra_args, expected_text', [
    ('without-the-required-model', {'sol': AGENTS['sol'].model}, {}, VALID_LOCK_ARGS, 'the required model opus did not run'),
    ('scored-again', None, {'rescoredFrom': 'artifacts/first'}, VALID_LOCK_ARGS, 'scored again'),
    ('another-pass-rule', None, {'passRuleSha256': 'sha256:' + '6' * 64}, VALID_LOCK_ARGS, OTHER_CODE),
    ('installed-server', None, {'installedServer': 'https://honua.example 1'}, VALID_LOCK_ARGS, 'serverImage'),
    ('unexpected-model-id', {'opus': 'wrong-id', 'sol': AGENTS['sol'].model}, {}, VALID_LOCK_ARGS, 'models'),
    ('unexpected-tasks', None, {'taskSetSha256': 'sha256:' + '9' * 64}, VALID_LOCK_ARGS, 'taskSetSha256'),
    ('mismatched-template', None, {'templateSha256': 'sha256:' + '8' * 64}, VALID_LOCK_ARGS, 'templateSha256'),
    ('mismatched-skill', None, {'skillSha256': 'sha256:' + '7' * 64}, VALID_LOCK_ARGS, 'skillSha256'),
    ('missing-skill', None, {}, ('--evidence-url', RUN_URL), 'skillSha256 is required'),
    ('malformed-skill', None, {}, ('--skill-sha256', 'not-a-digest', '--evidence-url', RUN_URL), 'skillSha256'),
    ('missing-evidence', None, {}, ('--skill-sha256', SKILL_SHA), 'evidenceUrl is required'),
    ('malformed-evidence', None, {}, ('--skill-sha256', SKILL_SHA, '--evidence-url', 'https://example.invalid/run/1'),
     'evidenceUrl'),
    ('sealed-held-out', None, {'heldOut': ['task-0']}, VALID_LOCK_ARGS, 'held-out'),
])
def test_lock_bound_report_rejects_unapproved_inputs(tmp_path, label, models, changes, extra_args, expected_text):
    lock_path, lock_sha = _write_lock(tmp_path)
    run_dir = _write_approved_run(tmp_path, label, models=models, **changes)
    code = main(['report', str(run_dir), '--lock', str(lock_path), *extra_args])
    assert code == 1
    results = json.loads((run_dir / 'case-results.json').read_text(encoding='utf-8'))
    assert results['candidateLockSha256'] == lock_sha
    assert results['cases'][0]['status'] == 'failed'
    assert expected_text in results['cases'][0]['detail']


@pytest.mark.parametrize('image, expected_status', [
    (LOCK_IMAGE_DIGEST, 'passed'),
    (LOCK_AMD64_DIGEST, 'passed'),
    ('ghcr.io/honua-io/honua-server@' + LOCK_ARM64_DIGEST, 'passed'),
    ('sha256:' + 'f' * 64, 'failed'),
])
def test_lock_bound_report_checks_operate_server_image(tmp_path, image, expected_status):
    lock_path, _ = _write_lock(tmp_path)
    run_dir = _write_approved_run(
        tmp_path, 'operate-' + expected_status + '-' + image[-4:],
        taskSetSha256=_shipped('operate.yaml'), templateSha256='', serverImage=image)
    code = main(['report', str(run_dir), '--lock', str(lock_path), *VALID_LOCK_ARGS])
    assert code == (0 if expected_status == 'passed' else 1)
    results = json.loads((run_dir / 'case-results.json').read_text(encoding='utf-8'))
    assert results['cases'][0]['id'] == 'operate-eval'
    assert results['cases'][0]['status'] == expected_status


def test_lock_bound_report_records_per_model_failure_detail(tmp_path):
    lock_path, _ = _write_lock(tmp_path)
    run_dir = _write_approved_run(tmp_path, 'failing-model')
    for path in sorted((run_dir / 'trials').glob('*/trial.json')):
        trial = json.loads(path.read_text(encoding='utf-8'))
        if trial['model'] == 'sol' and trial['arm'] == WITH_SKILL:
            trial['success'] = False
            path.write_text(json.dumps(trial), encoding='utf-8')
    code = main(['report', str(run_dir), '--lock', str(lock_path), *VALID_LOCK_ARGS])
    assert code == 1
    results = json.loads((run_dir / 'case-results.json').read_text(encoding='utf-8'))
    assert results['cases'][0]['status'] == 'failed'
    assert 'sol:' in results['cases'][0]['detail']
    assert 'below 0.90' in results['cases'][0]['detail']


def test_report_removes_stale_case_results_before_running(tmp_path):
    first = _write_approved_run(tmp_path, 'stale-first')
    second = _write_approved_run(tmp_path, 'stale-second', scorerSha256='different')
    stale = second / 'case-results.json'
    stale.write_text('{"cases":[{"status":"passed"}]}', encoding='utf-8')
    with pytest.raises(SystemExit, match='scorerSha256 differs'):
        main(['report', str(first), str(second)])
    assert not stale.exists()
    stale_plain = first / 'case-results.json'
    stale_plain.write_text('{"cases":[{"status":"passed"}]}', encoding='utf-8')
    main(['report', str(first)])
    assert not stale_plain.exists()
