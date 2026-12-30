import hashlib
import json
import shutil

import pytest

from ai_journey_eval import __main__ as command_line
from ai_journey_eval.__main__ import main
from ai_journey_eval.agents import AGENTS
from ai_journey_eval.install_parameters import InstallParameters
from ai_journey_eval.journey import ARMS, WITH_SKILL, WITHOUT_SKILL
from ai_journey_eval.pass_rule import trial_key
import release_gates as gates

IDENTITY = {'taskSetSha256': 't', 'templateSha256': 'i', 'scorerSha256': 'c', 'answerContract': 'a',
            'serverImage': 'v', 'models': {'opus': 'm'}, 'cliVersions': {'claude': '1'}}


@pytest.fixture
def finished_run(tmp_path):
    def write(name, arms, **changes):
        planned = [{'model': 'opus', 'arm': arm, 'task': f'task-{task}', 'run': run}
                   for arm in arms for task in range(15) for run in range(1, 6)]
        directory = tmp_path / name
        for index, trial in enumerate(planned):
            (directory / f'trials/{index}').mkdir(parents=True)
            sentences = 3 if trial['arm'] == WITH_SKILL else 5
            (directory / f'trials/{index}/trial.json').write_text(json.dumps(
                trial | {'status': 'scored', 'success': True, 'sentencesToDone': sentences, 'seconds': 1.0}))
        header = IDENTITY | {'skillSha256': 's', 'planned': planned} | changes
        (directory / 'campaign.json').write_text(json.dumps(header))
        return str(directory)
    return write


def test_exit_status_follows_the_verdict(finished_run):
    complete = finished_run('complete', ARMS)
    assert main(['report', complete]) == 0
    assert main(['report', finished_run('treated-only', [WITH_SKILL])]) == 1


def test_a_baseline_combines_with_a_later_run_of_a_changed_skill(finished_run):
    baseline = finished_run('baseline', [WITHOUT_SKILL], skillSha256='earlier')
    assert main(['report', baseline, finished_run('changed', [WITH_SKILL], skillSha256='later')]) == 0


@pytest.mark.parametrize('field', [*IDENTITY, 'skillSha256'])
def test_runs_that_differ_are_not_combined(finished_run, field):
    first = finished_run('first', ARMS)
    with pytest.raises(SystemExit, match=f'{field} differs'):
        main(['report', first, finished_run('second', [WITH_SKILL], **{field: 'other'})])


def test_a_trial_that_left_no_record_is_not_ignored(finished_run, tmp_path):
    directory = finished_run('partial', ARMS)
    (tmp_path / 'partial/trials/0/trial.json').unlink()
    assert main(['report', directory]) == 1


def test_held_out_tasks_show_in_no_number_until_revealed(finished_run, capsys):
    directory = finished_run('split', ARMS, heldOut=['task-0', 'task-1'])
    assert main(['report', directory]) == 1
    sealed = capsys.readouterr().out
    assert 'task-0' not in sealed and json.loads(sealed)['tuned']['opus'][WITH_SKILL]['runs'] == 65
    assert main(['report', directory, '--reveal-held-out']) == 0
    revealed = json.loads(capsys.readouterr().out)
    assert revealed['heldOut']['opus'][WITH_SKILL]['runs'] == 10
    assert revealed['models']['opus'][WITH_SKILL]['runs'] == 75


def test_only_unscored_trials_run_again_and_the_crash_stays_on_record(tmp_path, monkeypatch, capsys):
    output, tasks = tmp_path / 'out', tmp_path / 'tasks.yaml'
    (tmp_path / 'template.yaml').write_text(TEMPLATE)
    tasks.write_text(TASKS)
    skill = tmp_path / 'skill'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: demo\n---\n')
    statuses = iter(['scored', 'crashed', 'scored'])
    ran = []

    def write(campaign, planned, workers):
        for trial in planned:
            ran.append(trial['arm'])
            directory = campaign.output / 'trials' / '-'.join(map(str, trial_key(trial)))
            directory.mkdir(parents=True)
            (directory / 'trial.json').write_text(json.dumps(trial | {
                'status': next(statuses), 'success': True, 'sentencesToDone': 1, 'seconds': 1.0}))
    monkeypatch.setattr(command_line, 'run_trials', write)
    monkeypatch.setattr(command_line, '_cli_version', lambda command: '1')
    monkeypatch.setattr(command_line, 'require_maskable', lambda paths: None)
    inputs = ['--template', str(tmp_path / 'template.yaml'), '--tasks', str(tasks)]
    main(['run', *inputs, '--skill', str(skill), '--output', str(output), '--models', 'opus', '--runs', '1'])
    assert json.loads(capsys.readouterr().out)['verdict'] == 'invalid'
    main(['retry', str(output), *inputs])
    result = json.loads(capsys.readouterr().out)
    assert (result['verdict'], result['crashedAttempts']) == ('insufficient-sample', 1)
    assert ran == [WITHOUT_SKILL, WITH_SKILL, WITH_SKILL]
    shutil.rmtree(output / 'trials' / '-'.join(('opus', WITH_SKILL, 'plain', '1')))
    statuses, ran[:] = iter(['scored']), []
    main(['retry', str(output), *inputs])
    assert ran == [WITH_SKILL]
    monkeypatch.setattr(command_line, '_cli_version', lambda command: '2')
    with pytest.raises(SystemExit, match='cliVersions differs'):
        main(['retry', str(output), *inputs])
    monkeypatch.setattr(command_line, '_cli_version', lambda command: '1')
    tasks.write_text(TASKS.replace('Install it.', 'Install it now.'))
    with pytest.raises(SystemExit, match='taskSetSha256 differs'):
        main(['retry', str(output), *inputs])


def test_retry_stops_after_max_crash_retries(tmp_path, monkeypatch):
    output, tasks = tmp_path / 'out', tmp_path / 'tasks.yaml'
    (tmp_path / 'template.yaml').write_text(TEMPLATE)
    tasks.write_text(TASKS)
    skill = tmp_path / 'skill'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: demo\n---\n')

    def always_crash(campaign, planned, workers):
        for trial in planned:
            directory = campaign.output / 'trials' / '-'.join(map(str, trial_key(trial)))
            directory.mkdir(parents=True)
            (directory / 'trial.json').write_text(json.dumps(trial | {
                'status': 'crashed', 'success': False, 'sentencesToDone': None, 'seconds': 1.0}))

    monkeypatch.setattr(command_line, 'run_trials', always_crash)
    monkeypatch.setattr(command_line, '_cli_version', lambda command: '1')
    monkeypatch.setattr(command_line, 'require_maskable', lambda paths: None)
    inputs = ['--template', str(tmp_path / 'template.yaml'), '--tasks', str(tasks)]
    main(['run', *inputs, '--skill', str(skill), '--output', str(output), '--models', 'opus', '--runs', '1'])
    main(['retry', str(output), *inputs])
    with pytest.raises(SystemExit, match='retry limit'):
        main(['retry', str(output), *inputs])


TASKS = 'schema: honua.ai-journey-task-set/v1\nskill: demo\n' \
        'tasks: [{id: plain, opening: Install it., expected: {region: us-east-1}}]\n'
TEMPLATE = """
Parameters: {Email: {Type: String, Default: ''}}
Rules: {Region: {Assertions: [{Assert: !Equals [!Ref 'AWS::Region', us-east-1], AssertDescription: No.}]}}
Resources: {}
"""


@pytest.mark.parametrize('change,refusal', [
    ({'templateSha256': 'other'}, 'another installer template'),
    ({'answerContract': 'other'}, 'another answer format'),
    ({'planned': [{'model': 'opus', 'arm': WITH_SKILL, 'task': 'dropped', 'run': 1}]}, 'do not cover exactly'),
])
def test_rescoring_refuses_runs_it_cannot_stand_for(tmp_path, change, refusal):
    template, tasks = tmp_path / 'template.yaml', tmp_path / 'tasks.yaml'
    template.write_text(TEMPLATE)
    tasks.write_text(TASKS)
    header = {'templateSha256': 'sha256:' + hashlib.sha256(template.read_bytes()).hexdigest(),
              'answerContract': InstallParameters(template).answer_contract,
              'planned': [{'model': 'opus', 'arm': WITH_SKILL, 'task': 'plain', 'run': 1}]} | change
    (tmp_path / 'campaign.json').write_text(json.dumps(header))
    with pytest.raises(SystemExit, match=refusal):
        main(['rescore', str(tmp_path), '--template', str(template), '--tasks', str(tasks),
              '--output', str(tmp_path / 'new')])


def test_rescoring_keeps_the_record_of_crashed_attempts(tmp_path, capsys):
    template, tasks, first = tmp_path / 'template.yaml', tmp_path / 'tasks.yaml', tmp_path / 'first'
    template.write_text(TEMPLATE)
    tasks.write_text(TASKS)
    (first / 'crashed/opus-with-skill-plain-1/1').mkdir(parents=True)
    (first / 'crashed/opus-with-skill-plain-1/1/trial.json').write_text('{"status": "crashed"}')
    part = InstallParameters(template)
    (first / 'campaign.json').write_text(json.dumps(part.identity() | {
        'answerContract': part.answer_contract,
        'planned': [{'model': 'opus', 'arm': WITH_SKILL, 'task': 'plain', 'run': 1}]}))
    inputs = ['--template', str(template), '--tasks', str(tasks)]
    main(['rescore', str(first), *inputs, '--output', str(tmp_path / 'second')])
    assert json.loads(capsys.readouterr().out)['crashedAttempts'] == 1
    main(['rescore', str(tmp_path / 'second'), *inputs, '--output', str(tmp_path / 'third')])
    assert json.loads(capsys.readouterr().out)['crashedAttempts'] == 1


LOCK_TEMPLATE_SHA = 'sha256:' + '1' * 64
LOCK_IMAGE_DIGEST = 'sha256:' + '2' * 64
LOCK_AMD64_DIGEST = 'sha256:' + '3' * 64
LOCK_ARM64_DIGEST = 'sha256:' + '4' * 64
SKILL_SHA = 'sha256:' + '5' * 64
RUN_URL = 'https://github.com/honua-io/honua-release/actions/runs/123456'
APPROVED_MODELS = {name: AGENTS[name].model for name in sorted(AGENTS)}
VALID_LOCK_ARGS = ('--skill-sha256', SKILL_SHA, '--evidence-url', RUN_URL)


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
    return path, 'sha256:' + hashlib.sha256(raw).hexdigest()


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
    install_tasks = command_line._file_digest(command_line.TASK_SETS / 'install-parameters.yaml')
    header = {
        'taskSetSha256': install_tasks,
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
    ('single-model', {'opus': AGENTS['opus'].model}, {}, VALID_LOCK_ARGS, 'models'),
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
    operate_tasks = command_line._file_digest(command_line.TASK_SETS / 'operate.yaml')
    run_dir = _write_approved_run(
        tmp_path, 'operate-' + expected_status + '-' + image[-4:],
        taskSetSha256=operate_tasks, templateSha256='', serverImage=image)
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
