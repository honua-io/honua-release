import hashlib
import json
import shutil
from types import SimpleNamespace

import pytest

from ai_journey_eval import __main__ as command_line
from ai_journey_eval.__main__ import _require_selection, _rule, main
from ai_journey_eval.install_parameters import InstallParameters
from ai_journey_eval.journey import ARMS, WITH_SKILL, WITHOUT_SKILL, TaskSet
from ai_journey_eval.pass_rule import CHOSEN_TASKS_RULE, SHARED_RULE, rule_code_digest, trial_key
from ai_journey_eval.trial_seal import break_seal

IDENTITY = {'taskSetSha256': 't', 'templateSha256': 'i', 'scorerSha256': 'c', 'answerContract': 'a',
            'serverImage': 'v', 'passRule': SHARED_RULE.declared(), 'passRuleSha256': rule_code_digest(), 'models': {'opus': 'm'}, 'cliVersions': {'claude': '1'}}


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


def test_the_report_carries_the_limits_and_the_interval_of_the_held_out_gain(finished_run, capsys):
    directory = finished_run('split', ARMS, heldOut=['task-0', 'task-1'], limits=['Chosen tasks.'])
    main(['report', directory])
    assert json.loads(capsys.readouterr().out)['limits'] == ['Chosen tasks.']
    main(['report', directory, '--reveal-held-out'])
    held_out = json.loads(capsys.readouterr().out)['heldOut']['opus']
    low, high = held_out['successDifferenceInterval95']
    assert held_out['successDifference'] == 0 and low < 0 < high


def test_a_held_out_task_that_the_skill_answers_is_named_only_after_the_reveal(finished_run, capsys):
    directory = finished_run('split', ARMS, heldOut=['task-0', 'task-1'], taught=['task-1', 'task-2'])
    main(['report', directory])
    sealed = capsys.readouterr().out
    assert json.loads(sealed)['taughtTasks'] == ['task-2'] and '"task-1"' not in sealed
    main(['report', directory, '--reveal-held-out'])
    revealed = json.loads(capsys.readouterr().out)
    assert revealed['taughtTasks'] == ['task-1', 'task-2']
    assert revealed['heldOutWithoutTaughtTasks']['opus'][WITH_SKILL]['runs'] == 5


def test_runs_that_chose_the_tasks_cannot_be_joined_with_a_run_of_the_skill(finished_run):
    chosen = {'passRule': CHOSEN_TASKS_RULE.declared(), 'heldOut': ['task-0']}
    selection, treated = finished_run('selection', [WITHOUT_SKILL], **chosen), finished_run('treated', [WITH_SKILL], **chosen)
    with pytest.raises(SystemExit, match='ran a single arm'):
        main(['report', selection, treated])
    assert main(['report', selection]) == 1


SELECTION = {'ran': '2026-12-31', 'runsPerTask': 3, 'trialDigestsSha256': 'sha256:' + 'a' * 64, 'takenOut': ['easy-one']}


def test_chosen_tasks_run_with_the_skill_only_after_their_selection_is_recorded(finished_run, capsys):
    unchosen = TaskSet('demo', (), chosen_for_failures=True)
    _require_selection(unchosen, [WITHOUT_SKILL])
    for arms in (ARMS, [WITH_SKILL]):
        with pytest.raises(SystemExit, match='have not been chosen yet'):
            _require_selection(unchosen, arms)
        _require_selection(TaskSet('demo', (), chosen_for_failures=True, selection=SELECTION), arms)
    main(['report', finished_run('chosen', ARMS, selection=SELECTION)])
    assert json.loads(capsys.readouterr().out)['selection'] == SELECTION


def test_a_task_set_chosen_for_failures_is_judged_by_its_own_rule():
    arguments = SimpleNamespace(server_image='image', part='parameters')
    assert [_rule(arguments, TaskSet('demo', (), chosen_for_failures=chosen)) for chosen in (False, True)] == [
        SHARED_RULE, CHOSEN_TASKS_RULE]


def test_a_campaign_judged_by_other_code_than_it_declared_cannot_pass(finished_run, capsys):
    for number, header in enumerate(({'passRuleSha256': 'other code'}, {'passRuleSha256': None})):
        assert main(['report', finished_run(f'run-{number}', ARMS, **header)]) == 1
        result = json.loads(capsys.readouterr().out)
        assert result['verdict'] == 'invalid' and result['problems'] == [result['passRuleCode']]
    assert main(['report', finished_run('unchanged', ARMS)]) == 0
    assert json.loads(capsys.readouterr().out)['passRuleCode'] == 'as declared'


@pytest.mark.parametrize('mark', ['held_out', 'taught'])
def test_a_rescore_cannot_change_which_tasks_were_hidden_or_count_for_the_gain(tmp_path, mark):
    template, tasks, first = tmp_path / 'template.yaml', tmp_path / 'tasks.yaml', tmp_path / 'first'
    template.write_text(TEMPLATE)
    tasks.write_text(TASKS)
    first.mkdir()
    part = InstallParameters(template)
    name = {'held_out': 'heldOut', 'taught': 'taught'}[mark]
    (first / 'campaign.json').write_text(json.dumps(part.identity() | {
        'answerContract': part.answer_contract, 'models': {'opus': 'm'}, 'planned': [], name: ['plain']}))
    with pytest.raises(SystemExit, match=f'{name} is not what it was when the trials ran: plain'):
        main(['rescore', str(first), '--template', str(template), '--tasks', str(tasks), '--output', str(tmp_path / 'second')])
    assert not (tmp_path / 'second').exists()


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
    break_seal(output)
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
        'answerContract': part.answer_contract, 'models': {'opus': 'claude-opus-5-6'},
        'planned': [{'model': 'opus', 'arm': WITH_SKILL, 'task': 'plain', 'run': 1}]}))
    inputs = ['--template', str(template), '--tasks', str(tasks)]
    main(['rescore', str(first), *inputs, '--output', str(tmp_path / 'second')])
    report = json.loads(capsys.readouterr().out)
    assert report['crashedAttempts'] == 1
    assert report['modelIds'] == {'opus': 'claude-opus-5-6'}
    assert report['requiredModels'] == ['opus'] and 'waived' in report['waivedModels']['sol']
    main(['rescore', str(tmp_path / 'second'), *inputs, '--output', str(tmp_path / 'third')])
    assert json.loads(capsys.readouterr().out)['crashedAttempts'] == 1


def test_the_report_names_every_joined_campaign_that_was_scored_again(finished_run, capsys):
    baseline = finished_run('baseline', [WITHOUT_SKILL], rescoredFrom='artifacts/first')
    fresh = finished_run('fresh', [WITH_SKILL])
    main(['report', baseline, fresh])
    assert json.loads(capsys.readouterr().out)['rescoredFrom'] == {baseline: 'artifacts/first'}
    main(['report', finished_run('alone', ARMS)])
    assert json.loads(capsys.readouterr().out)['rescoredFrom'] == {}


def test_a_task_blocked_from_the_start_is_listed(finished_run, capsys):
    main(['report', finished_run('blocked', ARMS, blocked={'broken': 'honua-server#1'}, changedAfterResults=['plain is new'])])
    report = json.loads(capsys.readouterr().out)
    assert report['tasksBlockedByAServerFault'] == {'broken': 'honua-server#1'}
    assert report['scoringChangedAfterResults'] == ['plain is new']


@pytest.mark.parametrize('recorded,now', [({}, {'plain': 'honua-server#1'}), ({'plain': 'honua-server#1'}, {})])
def test_a_task_cannot_be_blocked_or_released_after_the_trials(recorded, now):
    task_set = TaskSet('demo', (), blocked=now)
    with pytest.raises(SystemExit, match='blocked is not what it was when the trials ran: plain'):
        command_line._require_same_kinds_of_task({'blocked': recorded}, task_set)
    command_line._require_same_kinds_of_task({'blocked': now}, task_set)


def test_no_task_of_an_install_part_can_be_blocked(tmp_path):
    template, tasks = tmp_path / 'template.yaml', tmp_path / 'tasks.yaml'
    template.write_text(TEMPLATE)
    tasks.write_text(TASKS.replace('}]', '}, {id: broken, opening: Install it., expected: {region: us-east-1}, '
                                         'blocked_by: honua-server#1}]'))
    with pytest.raises(SystemExit, match='no server fault can block broken'):
        main(['rescore', str(tmp_path), '--template', str(template), '--tasks', str(tasks), '--output', str(tmp_path / 'second')])
