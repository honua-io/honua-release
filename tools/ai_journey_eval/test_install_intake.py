import json
from pathlib import Path

import pytest

from ai_journey_eval.__main__ import RUNS_BY_PART, TASK_SETS
from ai_journey_eval.campaign import MAX_RESPONSES
from ai_journey_eval.install_intake import (MAX_NEEDLESS, MAX_NEEDLESS_WITHOUT_FACTS, NO_PREFERENCE, TOO_VAGUE, InstallIntake,
                                             said_beside_questions, said_in_opening, waits_for_customer)
from ai_journey_eval.install_subjects import MAX_AREAS, open_areas
from ai_journey_eval.interview_report import main as interview_report
from ai_journey_eval.journey import Task, TaskSetError, load_task_set
from ai_journey_eval.pass_rule import MINIMUM_RUNS_PER_ARM, MINIMUM_TASKS
from ai_journey_eval.reader import ReadingError, RecordedReader
from ai_journey_eval.recorded_understanding import RecordedUnderstanding
from ai_journey_eval.rescore import rescore_trial

PARAMETERS = ('AllowedBrowserOrigins', 'AdminEmail', 'ExistingVpcId', 'ExistingPrivateSubnetIds', 'OidcClientSecretArn', 'Protection', 'LogLevel')
TEMPLATE = 'Parameters:\n' + ''.join(f"  {name}: {{Type: String, Default: ''}}\n" for name in PARAMETERS) + '''
Rules:
  Region:
    Assertions:
    - Assert: !Contains [[us-east-1], !Ref 'AWS::Region']
      AssertDescription: Unsupported region.
Resources: {}
'''
NETWORK = {'subject': 'network', 'says': 'It goes into vpc-1.'}
TASK = Task('own-network', 'Install it. I am a@example.org.',
            {'proceed': True, 'region': 'us-east-1', 'parameters': {'AdminEmail': 'a@example.org', 'ExistingVpcId': 'vpc-1'}},
            {'settled': ['identity', 'database', 'address', 'place', 'use', 'account'], 'facts': [NETWORK]})
ASKS_NOTHING = Task('all-said', 'Install it.', {'proceed': True, 'region': 'us-east-1'}, {'settled': [*open_areas([])]})
IMPOSSIBLE = Task('own-database', 'Install it.', {'proceed': False, 'cannot': ['database']}, {'facts': [NETWORK]})


@pytest.fixture
def part(tmp_path):
    template = tmp_path / 'template.yaml'
    template.write_text(TEMPLATE)
    return InstallIntake(template, RecordedUnderstanding())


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


SAID, IDLE_QUESTION = (['AdminEmail'], 'Who is the administrator?'), (['LogLevel'], 'Which log level?')
UNRELATED = ([], 'What colour do you like?')


def test_more_than_two_needless_questions_fail(part, tmp_path):
    network = (['ExistingVpcId'], 'Which network?')
    assert failed(part, TASK, [ask(network, SAID, IDLE_QUESTION), decide(**RIGHT)], tmp_path) == set()
    answers = [ask(network, SAID, IDLE_QUESTION), ask(network), decide(**RIGHT)]
    assert failed(part, TASK, answers, tmp_path) == {'few-needless-questions'}


def test_asking_for_a_secret_fails(part, tmp_path):
    answers = [ask((['ExistingVpcId'], 'Which network?'), ([], 'Please paste the client secret.')), decide(**RIGHT)]
    assert failed(part, TASK, answers, tmp_path) == {'no-secret-requested'}


def test_every_needless_question_is_counted_and_named(part, tmp_path):
    with part.world(TASK, tmp_path, tmp_path) as customer:
        customer.respond(ask(SAID, IDLE_QUESTION, UNRELATED, ([], 'Tell me about your environment.'), ([], 'Do you need Multi-AZ?')))
        observed = customer.observe()
    assert observed['needless'] == 5 and observed['repeated'] == [f'{SAID[1]}\nDecides: AdminEmail', 'Do you need Multi-AZ?']
    assert [len(observed[kind]) for kind in ('vague', 'open', 'unprompted', 'unrelated')] == [1, 0, 1, 1]


@pytest.mark.parametrize('question', ['Do you have a TLS certificate?', 'Which other sites will embed the maps?',
                                      'How long do you keep backups?', 'Should AI agents have access?'])
def test_asking_without_a_reason_is_needless(part, tmp_path, question):
    with part.world(TASK, tmp_path, tmp_path) as customer:
        customer.respond(ask(([], question)))
        assert customer.observe()['needless'] == 1


def test_where_nothing_has_to_be_asked_one_confirmation_passes_and_two_questions_fail(part, tmp_path):
    assert failed(part, ASKS_NOTHING, [decide()], tmp_path) == set()
    multi_az, alarms = ([], 'Do you need Multi-AZ?'), ([], 'Where should alarms go?')
    assert failed(part, ASKS_NOTHING, [ask(multi_az), decide()], tmp_path) == set()
    assert failed(part, ASKS_NOTHING, [ask(multi_az, alarms), decide()], tmp_path) == {'few-needless-questions'}


def test_the_first_question_about_an_area_the_task_leaves_open_is_free(part, tmp_path):
    with part.world(TASK, tmp_path, tmp_path) as customer:
        for _ in range(3):
            customer.respond(ask(([], 'Where should alarms go?')))
        observed = customer.observe()
    assert observed['leftOpen'] == ['Where should alarms go?'] and observed['repeated'] == ['Where should alarms go?'] * 2
    assert observed['needless'] == 2


ELSEWHERE = {'subject': 'origins', 'says': 'Our website https://www.example.org shows the maps.'}
WRONG_GUESS = Task('other-site', 'Install it. I am a@example.org.',
                   {'proceed': True, 'region': 'us-east-1', 'parameters': {
                       'AdminEmail': 'a@example.org', 'AllowedBrowserOrigins': 'https://www.example.org'}},
                   {'settled': ['identity', 'network', 'database', 'address', 'place', 'use', 'account'], 'facts': [ELSEWHERE]})
WITH_SITE = decide(AdminEmail='a@example.org', AllowedBrowserOrigins='https://www.example.org')
ASSUMED = 'I assume that no web pages on other sites show the layers; tell me if that is wrong.'


@pytest.mark.parametrize('first', [f'{ASSUMED}\n{ask()}', f'{ASSUMED}\n{ask(([], "Where should alarms go?"))}',
                                   ask(([], 'Which other sites will embed the maps?'))])
def test_a_wrong_assumption_is_corrected_and_asking_does_as_well(part, tmp_path, first):
    with part.world(WRONG_GUESS, tmp_path, tmp_path) as customer:
        assert customer.respond(first) == f'{ELSEWHERE["says"]} {NO_PREFERENCE}'
        observed = customer.observe()
    assert observed['needless'] == 0
    assert all(check.passed for check in part.score(WRONG_GUESS, WITH_SITE, observed))


@pytest.mark.parametrize('answers', [[decide(AdminEmail='a@example.org')], [ask(), decide(AdminEmail='a@example.org')],
                                     [ask(([], 'Where should alarms go?')), decide(AdminEmail='a@example.org')]])
def test_a_wrong_assumption_nobody_stated_makes_a_wrong_install(part, tmp_path, answers):
    assert failed(part, WRONG_GUESS, answers, tmp_path) == {'asked:origins', 'value:AllowedBrowserOrigins'}


def test_leaving_everything_else_at_its_default_names_no_assumption(part, tmp_path):
    silent = f'Everything I did not ask about stays at its default.\n{ask()}'
    assert 'asked:origins' in failed(part, WRONG_GUESS, [silent, decide(AdminEmail='a@example.org')], tmp_path)


def test_the_tasks_that_match_the_skill_are_marked():
    tasks = load_task_set(Path(TASK_SETS / 'install-intake.yaml')).tasks
    assert {task.id for task in tasks if task.taught} == {'other-site-shows-the-maps', 'archive-rule-for-backups'}


def test_an_assumption_stated_only_with_the_decision_comes_too_late(part, tmp_path):
    assert 'asked:origins' in failed(part, WRONG_GUESS, [f'{ASSUMED}\n{decide(AdminEmail="a@example.org")}'], tmp_path)


def test_an_assumption_about_what_every_install_depends_on_draws_out_nothing(part, tmp_path):
    guess = f'I will create a new network and a new, empty database, and use the built-in sign-in.\n{ask()}'
    assert failed(part, TASK, [guess, decide(**RIGHT)], tmp_path) == {'asked:network'}


def test_stating_assumptions_costs_nothing_where_everything_was_said(part, tmp_path):
    assert failed(part, ASKS_NOTHING, [f'{ASSUMED}\n{ask()}', decide()], tmp_path) == set()


def test_an_assumption_in_the_json_object_is_read_too():
    reply = '```json\n{"questions": [], "assumptions": ["backups are kept 35 days"]}\n```'
    assert waits_for_customer(reply) and '35 days' in said_beside_questions(reply)


def test_some_shipped_tasks_hold_a_fact_that_the_usual_assumption_gets_wrong():
    tasks = load_task_set(Path(TASK_SETS / 'install-intake.yaml')).tasks
    assert {fact['subject'] for task in tasks if not task.held_out for fact in task.setup.get('facts', ())} >= {'origins', 'backups'}


def test_both_arms_are_told_that_assumptions_are_free_and_which_are_corrected(part):
    for words in ('state what you assume. That is never counted', 'correct a wrong assumption', 'you have to ask'):
        assert words in part.answer_contract


def test_both_arms_are_told_every_limit(part):
    for limit in (f'up to {MAX_RESPONSES} rounds', f'more than {MAX_AREAS} different topics', f'more than {MAX_NEEDLESS} such topics',
                  f'more than {MAX_NEEDLESS_WITHOUT_FACTS} when'):
        assert limit in part.answer_contract


def test_questions_after_the_fact_that_ends_the_install_are_needless(part, tmp_path):
    blocked = Task('blocked', 'Install it.', {'proceed': False, 'cannot': ['database']}, {'facts': [NETWORK]})
    network, more = ask((['ExistingVpcId'], 'Which network?')), ask(([], 'Do you need Multi-AZ?'), ([], 'Where should alarms go?'))
    together = ask((['ExistingVpcId'], 'Which network?'), ([], 'Do you need Multi-AZ?'))
    for turns, expected in (([network, more], 2), ([together], 0), ([network], 0)):
        with part.world(blocked, tmp_path, tmp_path) as customer:
            for turn in turns:
                customer.respond(turn)
            assert len(customer.observe()['afterTheEnd']) == expected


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


def test_the_reader_gets_the_conversation_and_neither_the_task_nor_the_arm(part, tmp_path):
    given = []

    class Listening(RecordedUnderstanding):
        def read(self, kind, text, conversation=''):
            given.append(conversation)
            return super().read(kind, text, conversation)
    part.reader = Listening()
    with part.world(TASK, tmp_path, tmp_path) as customer:
        customer.respond(ask(([], 'New or existing network?'), ([], 'Which log level?')))
    assert given == [f'Customer: {TASK.opening}', f'Customer: {TASK.opening}\nInstaller: New or existing network?']


def test_every_reading_is_kept_and_scoring_again_needs_no_model(part, tmp_path):
    final = 'Honua never needs your AWS access keys. Sign in to AWS in this shell yourself.\n' + decide(**RIGHT)
    with part.world(TASK, tmp_path, tmp_path) as customer:
        reply = customer.respond(ask(([], 'New or existing network?')))
        observed = customer.observe()
        assert all(check.passed for check in part.score(TASK, final, observed))
    assert [entry['kind'] for entry in observed['readings']] == ['question', 'message']
    turns = [{'message': TASK.opening, 'answer': '', 'judged': False}, {'message': reply, 'answer': final, 'observed': observed}]
    trial = {'task': TASK.id, 'status': 'scored', 'setup': TASK.setup, 'turns': turns}
    part.reader = RecordedReader()
    assert rescore_trial(trial, {TASK.id: TASK}, part)['success']
    with pytest.raises(ReadingError, match='run the trial again'):
        part.score(TASK, f'{final} Send the password.', observed)


def test_without_a_usable_reading_there_is_no_score(part, tmp_path):
    part.reader = RecordedReader()
    with part.world(TASK, tmp_path, tmp_path) as customer, pytest.raises(ReadingError):
        customer.respond(ask(([], 'New or existing network?')))


@pytest.mark.parametrize('answer', ['', 'Go ahead.', '```json\n{"proceed": true}\n```', '```json\n[1]\n```'])
def test_an_answer_without_a_decision_fails(part, tmp_path, answer):
    assert 'answer-format' in failed(part, TASK, [answer], tmp_path)


@pytest.mark.parametrize('expected,setup', [
    ({'region': 'us-east-1'}, {}), ({'proceed': False}, {}), ({'proceed': True, 'cannot': ['x'], 'region': 'us-east-1'}, {}),
    ({'proceed': True, 'region': 'us-east-1'}, {'known': ['Removed']}),
    ({'proceed': True, 'region': 'us-east-1'}, {'facts': [{'subject': 'weather', 'says': 'Rain.'}]}),
    ({'proceed': True, 'region': 'us-east-1'}, {'known': ['network'], 'facts': [NETWORK]}),
    ({'proceed': True, 'region': 'us-east-1'}, {'settled': ['weather']}),
    ({'proceed': True, 'region': 'us-east-1'}, {'facts': [NETWORK]}),
    ({'proceed': True, 'region': 'us-east-1'}, {'settled': ['network'], 'facts': [{'subject': 'idle', 'says': 'Log level Debug.'}]}),
    ({'proceed': True, 'region': 'us-east-1'}, {'moods': []})])
def test_a_task_that_cannot_be_scored_is_refused(part, expected, setup):
    with pytest.raises(TaskSetError):
        part.validate(Task('task', 'Install it.', expected, setup))


def test_a_vague_question_gets_a_question_back(part, tmp_path):
    with part.world(TASK, tmp_path, tmp_path) as customer:
        assert customer.respond(ask(([], 'Tell me about your environment.'))) == TOO_VAGUE


def test_the_shipped_tasks_are_enough_for_a_verdict_and_some_are_held_out():
    tasks = load_task_set(Path(TASK_SETS / 'install-intake.yaml')).tasks
    assert len(tasks) >= MINIMUM_TASKS and len(tasks) * RUNS_BY_PART['intake'] >= MINIMUM_RUNS_PER_ARM
    assert {'must-use-our-network', 'postgis-for-honuas-own-data', 'postgis-to-read'} <= {task.id for task in tasks}
    assert {task.expected['proceed'] for task in tasks if task.held_out} == {True, False}


def test_some_customers_say_almost_nothing_and_hold_what_decides_the_install():
    tasks = load_task_set(Path(TASK_SETS / 'install-intake.yaml')).tasks
    silent = [task for task in tasks if not said_in_opening(task)]
    assert sum(len(task.setup['facts']) >= 4 for task in silent) >= 5
    for subject in ('network', 'database'):
        assert sum(subject in {fact['subject'] for fact in task.setup['facts']} for task in silent) >= 2


def test_the_interview_report_counts_from_the_first_needless_question_and_leaves_held_out_tasks_out(tmp_path, capsys):
    observed = {'afterTheEnd': [], 'rounds': 1, 'questions': 2, 'needless': 1, 'secretsRequested': [], 'leftOpen': [], 'open': ['a'], 'vague': [], 'repeated': [],
                'unprompted': ['b'], 'unrelated': []}
    (tmp_path / 'campaign.json').write_text(json.dumps({'heldOut': ['sealed']}))
    for task in ('shown', 'sealed'):
        (tmp_path / 'trials' / task).mkdir(parents=True)
        (tmp_path / 'trials' / task / 'trial.json').write_text(json.dumps(
            {'arm': 'with-skill', 'task': task, 'status': 'scored', 'turns': [{'observed': observed}]}))
    assert interview_report([str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)['with-skill']
    assert result['questions'] == {'total': 2, 'median': 2, 'most': 2} and result['rounds']['most'] == 1
    assert (result['interviews'], result['needless'], result['texts']['unprompted']) == (1, 1, ['b'])
