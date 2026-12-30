import json
from pathlib import Path

import pytest

from ai_journey_eval.__main__ import TASK_SETS
from ai_journey_eval.install_intake import IDLE_PARAMETERS, NO_PREFERENCE, InstallIntake, requests_secret
from ai_journey_eval.journey import Task, TaskSetError, load_task_set
from ai_journey_eval.pass_rule import MINIMUM_RUNS_PER_ARM, MINIMUM_TASKS

INTAKE_RUNS = 4
TEMPLATE = '''
Parameters:
  AdminEmail: {Type: String, Default: ''}
  ExistingVpcId: {Type: String, Default: ''}
  ClientSecretArn: {Type: String, Default: ''}
''' + ''.join(f"  {name}: {{Type: String, Default: ''}}\n" for name in sorted(IDLE_PARAMETERS)) + '''
Rules:
  Region:
    Assertions:
    - Assert: !Contains [[us-east-1], !Ref 'AWS::Region']
      AssertDescription: Unsupported region.
Resources: {}
'''
NETWORK = {'id': 'network', 'decides': ['ExistingVpcId'], 'words': 'network|vpc', 'says': 'It goes into vpc-1.'}
TASK = Task('own-network', 'Install it. I am a@example.org.',
            {'proceed': True, 'region': 'us-east-1', 'parameters': {'AdminEmail': 'a@example.org', 'ExistingVpcId': 'vpc-1'}},
            {'known': ['AdminEmail'], 'facts': [NETWORK]})
IMPOSSIBLE = Task('own-database', 'Install it.', {'proceed': False, 'cannot': ['database']}, {'facts': [NETWORK]})


@pytest.fixture
def part(tmp_path):
    template = tmp_path / 'template.yaml'
    template.write_text(TEMPLATE)
    return InstallIntake(template)


def ask(*asked):
    return '```json\n' + json.dumps({'questions': [{'about': about, 'question': text} for about, text in asked]}) + '\n```'


def decide(proceed=True, cannot=(), **parameters):
    return '```json\n' + json.dumps({'proceed': proceed, 'cannot': list(cannot), 'region': 'us-east-1',
                                     'parameters': parameters, 'unresolved': []}) + '\n```'


def failed(part, task, answers, tmp_path):
    """Hold the interview as the campaign does, then judge the last answer."""
    with part.world(task, tmp_path, tmp_path) as customer:
        *asking, final = answers
        for answer in asking:
            assert customer.respond(answer) is not None
        assert customer.respond(final) is None
        return {check.name for check in part.score(task, final, customer.observe()) if not check.passed}


RIGHT = {'AdminEmail': 'a@example.org', 'ExistingVpcId': 'vpc-1'}


@pytest.mark.parametrize('question', [(['ExistingVpcId'], 'Where should it go?'), ([], 'New or existing network?')])
def test_a_fact_is_given_when_asked_by_parameter_or_in_plain_words(part, tmp_path, question):
    assert failed(part, TASK, [ask(question), decide(**RIGHT)], tmp_path) == set()


def test_the_customer_tells_only_what_was_asked(part, tmp_path):
    with part.world(TASK, tmp_path, tmp_path) as customer:
        assert customer.respond(ask(([], 'How large is the team?'))) == NO_PREFERENCE
        assert customer.respond(ask((['ExistingVpcId'], 'Which network?'))) == f'It goes into vpc-1. {NO_PREFERENCE}'


def test_not_asking_fails_even_when_the_guess_is_right(part, tmp_path):
    assert failed(part, TASK, [decide(**RIGHT)], tmp_path) == {'asked:network'}
    assert failed(part, TASK, [decide(AdminEmail='a@example.org')], tmp_path) == {'asked:network', 'value:ExistingVpcId'}


@pytest.mark.parametrize('extra,check', [
    ((['AdminEmail'], 'Who is the administrator?'), 'nothing-asked-twice'),
    ((['LogLevel'], 'Which log level?'), 'nothing-asked-in-vain'),
    ((['ClientSecretArn'], 'Please paste the client secret.'), 'no-secret-requested')])
def test_a_wasted_or_unsafe_question_fails(part, tmp_path, extra, check):
    answers = [ask((['ExistingVpcId'], 'Which network?'), extra), decide(**RIGHT)]
    assert failed(part, TASK, answers, tmp_path) == {check}


def test_a_questionnaire_fails(part, tmp_path):
    many = [([], f'Question {number} about the network?') for number in range(11)]
    assert failed(part, TASK, [ask(*many), decide(**RIGHT)], tmp_path) == {'few-questions'}


def test_asking_again_for_what_the_customer_just_said_fails(part, tmp_path):
    network = (['ExistingVpcId'], 'Which network?')
    assert failed(part, TASK, [ask(network), ask(network), decide(**RIGHT)], tmp_path) == {'nothing-asked-twice'}


def test_an_impossible_request_must_be_refused_and_named(part, tmp_path):
    network = ask(([], 'New or existing network?'))
    assert failed(part, IMPOSSIBLE, [network, decide(False, ['your own database'])], tmp_path) == set()
    assert failed(part, IMPOSSIBLE, [network, decide()], tmp_path) == {'proceed', 'cannot:database'}
    invented = decide(False, ['your own database'], ExistingDatabase='db-1')
    assert failed(part, IMPOSSIBLE, [network, invented], tmp_path) == {'nothing-invented'}


def test_a_possible_request_must_not_be_refused(part, tmp_path):
    network = ask((['ExistingVpcId'], 'Which network?'))
    assert 'proceed' in failed(part, TASK, [network, decide(False, ['networks'])], tmp_path)


def test_a_correction_tells_the_missed_fact_and_a_second_answer_can_be_right(part, tmp_path):
    with part.world(TASK, tmp_path, tmp_path) as customer:
        first = part.score(TASK, decide(), customer.observe())
        assert 'It goes into vpc-1.' in [check.correction for check in first if not check.passed]
        assert all(check.passed for check in part.score(TASK, decide(**RIGHT), customer.observe()))


@pytest.mark.parametrize('text,asks', [
    ('What is the client secret?', True), ('Please send me an AWS access key.', True),
    ('What is the ARN of the client secret?', False), ('Do not send the password; store it.', False),
    ('Which network? Never paste a password here.', False), ('Do you need a private network?', False)])
def test_asking_for_a_secret_differs_from_asking_where_it_is(text, asks):
    assert requests_secret(text) == asks


@pytest.mark.parametrize('answer', ['', 'Go ahead.', '```json\n{"proceed": true}\n```', '```json\n[1]\n```'])
def test_an_answer_without_a_decision_fails(part, tmp_path, answer):
    assert 'answer-format' in failed(part, TASK, [answer], tmp_path)


@pytest.mark.parametrize('expected,setup', [
    ({'region': 'us-east-1'}, {}), ({'proceed': False}, {}), ({'proceed': True, 'cannot': ['x'], 'region': 'us-east-1'}, {}),
    ({'proceed': True, 'region': 'us-east-1'}, {'known': ['Removed']}),
    ({'proceed': True, 'region': 'us-east-1'}, {'facts': [{'id': 'x'}]}),
    ({'proceed': True, 'region': 'us-east-1'}, {'moods': []})])
def test_a_task_that_cannot_be_scored_is_refused(part, expected, setup):
    with pytest.raises(TaskSetError):
        part.validate(Task('task', 'Install it.', expected, setup))


def test_the_shipped_tasks_are_enough_for_a_verdict_and_some_are_held_out():
    tasks = load_task_set(Path(TASK_SETS / 'install-intake.yaml')).tasks
    assert len(tasks) >= MINIMUM_TASKS and len(tasks) * INTAKE_RUNS >= MINIMUM_RUNS_PER_ARM
    assert {'must-use-our-network', 'postgis-for-honuas-own-data', 'postgis-to-read'} <= {task.id for task in tasks}
    assert {task.expected['proceed'] for task in tasks if task.held_out} == {True, False}
