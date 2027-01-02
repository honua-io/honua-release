from itertools import product

import pytest

from ai_journey_eval.journey import ARMS, WITH_SKILL, WITHOUT_SKILL
from ai_journey_eval.pass_rule import CHOSEN_TASKS_RULE, PART_RULES, SHARED_RULE, Terms, judge, rule_code_digest
from ai_journey_eval.sample_statistics import (difference_interval, lower_with_treatment_p, median_interval,
                                               wilson_interval)

TASKS = tuple(f'task-{number}' for number in range(15))
RUNS = range(1, 6)


def campaign(failures=(), sentences=None):
    """One scored trial per cell; `failures` holds the (arm, task, run) cells whose first answer was wrong."""
    trials = []
    for arm, task, run in product(ARMS, TASKS, RUNS):
        success = (arm, task, run) not in failures
        done = (sentences or {}).get(arm, 3) if success else 5
        trials.append({'model': 'opus', 'arm': arm, 'task': task, 'run': run, 'status': 'scored',
                       'success': success, 'sentencesToDone': done, 'seconds': 10.0})
    return trials


def failing(arm, tasks, runs=RUNS):
    return {(arm, task, run) for task in tasks for run in runs}


def verdict_of(trials):
    return judge(trials, trials)['verdict']


def problems_of(trials):
    return ' '.join(judge(trials, trials)['models']['opus']['problems'])


def one_run_of(arm, tasks):
    return failing(arm, tasks, runs=(1,))


def test_a_campaign_without_the_required_model_does_not_pass():
    trials = [trial | {'model': 'sol'} for trial in campaign(failing(WITHOUT_SKILL, TASKS[:4]))]
    result = judge(trials, trials)
    assert result['verdict'] == 'insufficient-sample' and result['models']['sol']['verdict'] == 'pass'
    assert result['problems'] == ['the required model opus did not run']


def test_large_success_gain_passes():
    result = judge(*[campaign(failing(WITHOUT_SKILL, TASKS[:4]))] * 2)
    assert result['verdict'] == 'pass'
    assert result['models']['opus']['comparison']['moreSuccess'] is True


def test_gain_below_fifteen_points_fails_even_when_significant():
    trials = campaign(failing(WITHOUT_SKILL, TASKS[:3]) | one_run_of(WITH_SKILL, TASKS[3:8]))
    assert judge(trials, trials)['models']['opus']['comparison']['successP'] < 0.025
    assert 'no measurable gain' in problems_of(trials)


def test_fewer_sentences_pass_when_both_arms_already_succeed():
    assert verdict_of(campaign(sentences={WITHOUT_SKILL: 5, WITH_SKILL: 4})) == 'pass'


def test_a_skill_without_measurable_gain_fails_where_there_was_room_for_one():
    trials = campaign(failing(WITHOUT_SKILL, TASKS[:3]) | failing(WITH_SKILL, TASKS[3:4]))
    assert 'no measurable gain' in problems_of(trials)


def test_a_skill_that_changes_nothing_does_not_pass_however_good_the_baseline():
    result = judge(campaign(), campaign())
    assert result['verdict'] == 'no-gain-shown' and 'cannot show a gain' in problems_of(campaign())
    assert result['models']['opus']['product'] == {'clearWithoutSkill': True, 'tasksUnclearWithoutSkill': []}


def test_a_clear_product_still_names_the_task_agents_cannot_do_without_the_skill():
    trials = campaign(failing(WITHOUT_SKILL, TASKS[:1]))
    assert judge(trials, trials)['models']['opus']['product'] == {
        'clearWithoutSkill': True, 'tasksUnclearWithoutSkill': ['task-0']}


def test_an_unclear_product_is_reported_even_when_the_skill_passes():
    trials = campaign(failing(WITHOUT_SKILL, TASKS[:4]))
    assert judge(trials, trials)['models']['opus']['product']['clearWithoutSkill'] is False


def test_low_success_with_the_skill_fails_however_large_the_gain():
    trials = campaign(failing(WITHOUT_SKILL, TASKS) | failing(WITH_SKILL, TASKS[:2]))
    assert 'below 0.90' in problems_of(trials)


def test_fewer_sentences_cannot_buy_lower_success():
    trials = campaign(one_run_of(WITH_SKILL, TASKS[:4]), sentences={WITHOUT_SKILL: 9, WITH_SKILL: 3})
    assert problems_of(trials) == 'the skill does harm: success fell from 1.00 to 0.95'


def test_a_loss_within_noise_is_not_harm():
    assert verdict_of(campaign(one_run_of(WITH_SKILL, TASKS[:3]))) == 'no-gain-shown'


def test_a_small_loss_is_harm_when_chance_does_not_explain_it():
    trials = [trial | {'task': f'{group}-{trial["task"]}', 'success': trial['success'] and not (
                  group < 8 and trial['arm'] == WITH_SKILL and trial['task'] == 'task-0' and trial['run'] > 1)}
              for group in range(16) for trial in campaign()]
    assert problems_of(trials).startswith('the skill does harm: success fell from 1.00 to 0.97')


def test_one_task_that_usually_fails_is_not_averaged_away():
    trials = campaign(failing(WITHOUT_SKILL, TASKS[:5]) | failing(WITH_SKILL, TASKS[:1]))
    assert problems_of(trials) == 'task task-0 usually fails with the skill'


def test_never_done_baseline_counts_as_more_sentences_than_any_finished_run():
    trials = [trial | {'sentencesToDone': None} if trial['arm'] == WITHOUT_SKILL else trial for trial in campaign()]
    assert verdict_of(trials) == 'pass'


def test_every_model_must_pass_on_its_own():
    good = campaign(failing(WITHOUT_SKILL, TASKS[:4]))
    useless = [trial | {'model': 'sol'} for trial in campaign(failing(WITH_SKILL, TASKS[:1]))]
    assert verdict_of(good + useless) == 'fail'


@pytest.mark.parametrize('keep', [lambda trial: trial['run'] < 5, lambda trial: trial['task'] != 'task-0'])
def test_below_the_minimum_sample_nothing_is_declared(keep):
    trials = [trial for trial in campaign(failing(WITHOUT_SKILL, TASKS)) if keep(trial)]
    result = judge(trials, trials)
    assert result['verdict'] == 'insufficient-sample'
    assert 'comparison' not in result['models']['opus']


def test_many_runs_of_few_tasks_are_insufficient():
    trials = [trial | {'task': f"task-{int(trial['task'][5:]) % 5}", 'run': trial['run'] + 5 * int(trial['task'][5:])}
              for trial in campaign(failing(WITHOUT_SKILL, TASKS))]
    assert verdict_of(trials) == 'insufficient-sample'


@pytest.mark.parametrize('trials', [[], campaign()[:-1], campaign() + campaign()[:1]])
def test_zero_missing_or_repeated_trials_are_invalid(trials):
    assert judge(campaign(), trials)['verdict'] == 'invalid'


def test_run_counts_that_match_without_the_same_runs_are_unpaired():
    trials = [trial | {'run': trial['run'] + 5} if trial['arm'] == WITH_SKILL else trial for trial in campaign()]
    assert verdict_of(trials) == 'invalid'


def test_empty_plan_is_invalid():
    assert judge([], [])['verdict'] == 'invalid'


def test_a_crashed_trial_is_invalid_even_when_the_rest_would_pass():
    trials = campaign(failing(WITHOUT_SKILL, TASKS[:4]))
    trials[-1] = trials[-1] | {'status': 'crashed', 'success': False, 'sentencesToDone': None}
    assert judge(trials, trials)['problems'] == ['1 trials did not run to a score']


def test_a_missing_arm_is_invalid():
    assert verdict_of([trial for trial in campaign() if trial['arm'] == WITH_SKILL]) == 'invalid'


def test_pooling_reaches_significance_that_one_task_cannot():
    one_task = {'a': [1.0] * 3}, {'a': [0.0] * 3}
    assert lower_with_treatment_p(*one_task) == pytest.approx(1 / 20)
    both = {'a': [1.0] * 3, 'b': [1.0] * 3}, {'a': [0.0] * 3, 'b': [0.0] * 3}
    assert lower_with_treatment_p(*both) == pytest.approx(1 / 400)
    assert lower_with_treatment_p(*reversed(both)) == 1


def test_task_difficulty_alone_is_not_an_effect():
    same = {'easy': [0.0] * 5, 'hard': [1.0] * 5}
    assert lower_with_treatment_p(same, same) == 1


def test_large_campaigns_are_judged_quickly():
    runs = {'task': [1.0] * 40}, {'task': [0.0] * 40}
    assert lower_with_treatment_p(*runs) < 1e-20


def test_intervals():
    assert wilson_interval(75, 75) == [0.9513, 1.0]
    low, high = difference_interval((60, 75), (72, 75))
    assert 0.05 < low < 0.16 < high < 0.28
    assert median_interval(list(range(1, 11))) == [2, 9]
    assert median_interval([1, 2, 3]) is None


INTAKE = Terms(PART_RULES['intake'], frozenset(TASKS[:3]))
HELPED = failing(WITHOUT_SKILL, TASKS[:6])


def interviews(failures=HELPED, sentences=None, costs=None):
    """`costs` gives each arm's needless questions and rounds, by default none and one."""
    trials = []
    for trial in campaign(failures, sentences):
        needless, rounds = (costs or {}).get(trial['arm'], (0, 1))
        observed = {'needless': needless, 'rounds': rounds(trial) if callable(rounds) else rounds}
        trials.append(trial | {'turns': [{'judged': False, 'observed': {}}, {'judged': True, 'observed': observed}]})
    return trials


def intake_result(trials, terms=INTAKE):
    result = judge(trials, trials, terms)
    return result['verdict'], ' '.join(result['models']['opus']['problems'])


def test_an_interview_that_gains_success_at_little_cost_passes():
    assert intake_result(interviews()) == ('pass', '')


def test_fewer_sentences_are_no_gain_for_an_interview():
    trials = interviews(failures=(), sentences={WITHOUT_SKILL: 9, WITH_SKILL: 3})
    assert verdict_of(trials) == 'pass'
    verdict, problems = intake_result(trials)
    assert verdict == 'no-gain-shown' and 'sentences' not in problems


@pytest.mark.parametrize('without,with_skill,verdict', [(0, 0.5, 'pass'), (0, 0.6, 'fail'), (2, 2, 'pass'), (2, 3, 'fail')])
def test_needless_questions_may_not_exceed_the_other_arm_or_the_floor(without, with_skill, verdict):
    trials = interviews(costs={WITHOUT_SKILL: (without, 1), WITH_SKILL: (with_skill, 1)})
    assert intake_result(trials)[0] == verdict


@pytest.mark.parametrize('slow_runs,verdict', [(7, 'pass'), (8, 'fail')])
def test_nine_of_ten_interviews_end_within_two_rounds(slow_runs, verdict):
    def rounds(trial):
        return 3 if TASKS.index(trial['task']) * 5 + trial['run'] <= slow_runs else 2
    assert intake_result(interviews(costs={WITH_SKILL: (0, rounds)}))[0] == verdict


def test_an_interview_without_a_decision_counts_as_too_long():
    trials = interviews(costs={WITH_SKILL: (0, 2)})
    cut = [trial | {'turns': trial['turns'][:1]} if trial['arm'] == WITH_SKILL and trial['run'] == 1 else trial for trial in trials]
    assert '80% of the interviews' in intake_result(cut)[1]


def test_the_gain_must_carry_over_to_the_held_out_tasks():
    elsewhere = interviews(failures=failing(WITHOUT_SKILL, TASKS[3:9]))
    verdict, problems = intake_result(elsewhere)
    assert verdict == 'no-gain-shown' and problems == 'success on the held-out tasks differs by 0 points, not by at least 15'
    assert 'no held-out task ran' in intake_result(interviews(), Terms(PART_RULES['intake']))[1]


DECLARED_BY_ALL = {
    'requiredSuccess': 0.9, 'requiredTaskSuccess': 0.6667, 'requiredSuccessGain': 0.15, 'requiredSentenceRatio': 0.8,
    'toleratedSuccessLoss': 0.05, 'significance': 0.025, 'minimumRunsPerArm': 75, 'minimumRunsPerTask': 3,
    'minimumTasks': 10, 'requiredModels': ['opus']}
DECLARED = {
    'shared': DECLARED_BY_ALL | {'gains': ['moreSuccess', 'fewerSentences'], 'held_out_gain': False, 'interview': None},
    'intake': DECLARED_BY_ALL | {'gains': ['moreSuccess'], 'held_out_gain': True,
                                 'interview': {'needless_floor': 0.5, 'rounds': 2, 'share_within_rounds': 0.9}}}
RECORDED = {
    'gain everywhere': interviews(),
    'gain on the tuned tasks alone': interviews(failures=failing(WITHOUT_SKILL, TASKS[3:9])),
    'fewer sentences alone': interviews(failures=(), sentences={WITHOUT_SKILL: 9, WITH_SKILL: 3}),
    'harm': interviews(failures=failing(WITH_SKILL, TASKS[:4])),
    'one broken task': interviews(failures=HELPED | failing(WITH_SKILL, TASKS[14:15]))}


@pytest.mark.parametrize('kind,verdicts', [
    ('shared', ['pass', 'pass', 'pass', 'fail', 'fail']),
    ('intake', ['pass', 'no-gain-shown', 'no-gain-shown', 'fail', 'fail'])])
def test_a_campaign_of_an_existing_kind_keeps_its_rule_and_its_verdicts(kind, verdicts):
    """Parameters, procedure and operate are judged by the shared rule. Change these lines only to change that rule."""
    plan = {'passRule': DECLARED[kind], 'passRuleSha256': rule_code_digest(), 'heldOut': TASKS[:3]}
    terms = Terms.of(plan)
    assert terms.rule == {'shared': SHARED_RULE, 'intake': PART_RULES['intake']}[kind] and list(PART_RULES) == ['intake']
    assert [judge(trials, trials, terms)['verdict'] for trials in RECORDED.values()] == verdicts


def test_tasks_chosen_for_their_failures_prove_nothing_without_held_out_tasks():
    held_out = frozenset(TASKS[:3])
    chosen_only = campaign(failing(WITHOUT_SKILL, TASKS[3:9]))
    assert verdict_of(chosen_only) == 'pass'
    assert intake_result(chosen_only, Terms(CHOSEN_TASKS_RULE, held_out))[0] == 'no-gain-shown'
    assert intake_result(campaign(HELPED), Terms(CHOSEN_TASKS_RULE, held_out)) == ('pass', '')
    assert Terms.of({'passRule': CHOSEN_TASKS_RULE.declared()}).rule is CHOSEN_TASKS_RULE


def test_a_gain_must_hold_without_the_tasks_written_to_match_the_skill():
    held_out, taught = frozenset(TASKS[:2]), frozenset(TASKS[2:6])
    trials = interviews(failures=failing(WITHOUT_SKILL, TASKS[:6]))
    assert intake_result(trials, Terms(PART_RULES['intake'], held_out))[0] == 'pass'
    terms = Terms(PART_RULES['intake'], held_out, taught)
    verdict, problems = intake_result(trials, terms)
    assert verdict == 'pass' and problems == ''
    fewer = interviews(failures=failing(WITHOUT_SKILL, TASKS[1:6]))
    verdict, problems = intake_result(fewer, terms)
    assert verdict == 'no-gain-shown' and problems.startswith('the gain does not hold without the tasks written to match')
    compared = judge(fewer, fewer, terms)['models']['opus']['comparisonWithoutTaughtTasks']
    assert compared['runs'] == 55 and compared['successDifference'] == round(1 / 11, 4)


def test_a_held_out_gain_must_hold_without_the_held_out_tasks_that_the_skill_answers():
    held_out, taught = frozenset(TASKS[:4]), frozenset(TASKS[:2])
    resting_on_taught = campaign(failing(WITHOUT_SKILL, TASKS[:2] + TASKS[4:9]))
    assert intake_result(resting_on_taught, Terms(CHOSEN_TASKS_RULE, held_out))[0] == 'pass'
    verdict, problems = intake_result(resting_on_taught, Terms(CHOSEN_TASKS_RULE, held_out, taught))
    assert verdict == 'no-gain-shown' and problems.startswith('without the held-out tasks that the skill answers: success on the')
    assert intake_result(campaign(failing(WITHOUT_SKILL, TASKS[:9])), Terms(CHOSEN_TASKS_RULE, held_out, taught))[0] == 'pass'
    assert intake_result(campaign(HELPED), Terms(CHOSEN_TASKS_RULE, held_out, held_out))[0] == 'no-gain-shown'


def test_a_taught_task_still_counts_for_success_and_for_its_own_rate():
    trials = interviews(failures=HELPED | failing(WITH_SKILL, TASKS[10:11]))
    assert intake_result(trials, Terms(PART_RULES['intake'], frozenset(TASKS[:3]), frozenset(TASKS[10:11])))[0] == 'fail'


@pytest.mark.parametrize('failures,verdict', [(HELPED, 'invalid'), (failing(WITH_SKILL, TASKS[:1]), 'fail'), ((), 'invalid')])
def test_changed_rule_code_never_leads_to_a_verdict_that_could_ship(failures, verdict):
    trials = campaign(failures)
    result = judge(trials, trials, Terms(same_code=False))
    assert result['verdict'] == verdict and 'may have changed after the trials' in result['problems'][0]


def test_every_number_and_the_code_of_the_rule_are_declared():
    assert {'minimumTasks', 'minimumRunsPerTask', 'minimumRunsPerArm', 'requiredModels'} <= SHARED_RULE.declared().keys()
    assert not Terms.of({}).same_code and Terms.of({'passRuleSha256': rule_code_digest()}).same_code


def test_a_campaign_is_judged_by_the_rule_it_declared():
    assert Terms.of({}).rule == SHARED_RULE
    declared = PART_RULES['intake'].declared()
    assert Terms.of({'passRule': declared, 'heldOut': ['a']}) == Terms(
        PART_RULES['intake'], frozenset({'a'}), same_code=False)
    for change in ({'requiredSuccess': 0.5}, {'minimumTasks': 1}, {'requiredModels': []}):
        with pytest.raises(SystemExit, match='another pass rule'):
            Terms.of({'passRule': declared | change})
