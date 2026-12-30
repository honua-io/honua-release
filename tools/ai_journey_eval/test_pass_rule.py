from itertools import product

import pytest

from ai_journey_eval.journey import ARMS, WITH_SKILL, WITHOUT_SKILL
from ai_journey_eval.pass_rule import judge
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


def test_no_gain_is_needed_when_the_baseline_leaves_no_room():
    result = judge(campaign(), campaign())
    assert result['verdict'] == 'pass'
    assert result['models']['opus']['comparison']['gainRequired'] is False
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
    assert verdict_of(campaign(one_run_of(WITH_SKILL, TASKS[:3]))) == 'pass'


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


def test_missing_or_unexpected_required_models_are_invalid():
    opus_only = campaign(failing(WITHOUT_SKILL, TASKS[:4]))
    result = judge(opus_only, opus_only, required_models=('opus', 'sol'))
    assert result['verdict'] == 'invalid'
    assert 'sol' in ' '.join(result['problems'])
    both = opus_only + [trial | {'model': 'sol'} for trial in opus_only]
    assert judge(both, both, required_models=('opus', 'sol'))['verdict'] == 'pass'
    assert judge(both, both, required_models=('opus',))['verdict'] == 'invalid'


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
