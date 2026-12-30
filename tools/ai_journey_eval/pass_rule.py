"""The pass rule: whether a skill earns its place, decided from trial records alone."""
from __future__ import annotations

from collections import Counter, defaultdict
from fractions import Fraction
import math
import statistics

from ai_journey_eval.journey import ARMS, WITH_SKILL, WITHOUT_SKILL
from ai_journey_eval.sample_statistics import (difference_interval, lower_with_treatment_p, median_interval,
                                               wilson_interval)

MINIMUM_RUNS_PER_TASK = 3
MINIMUM_TASKS = 10
# The pooled test sees success rise from 0.80 to 0.95 about three times in four at SIGNIFICANCE.
MINIMUM_RUNS_PER_ARM = 75
# Two routes to a gain share a 5% error rate.
SIGNIFICANCE = 0.025
REQUIRED_SUCCESS = Fraction(90, 100)
REQUIRED_TASK_SUCCESS = Fraction(2, 3)
REQUIRED_SUCCESS_GAIN = Fraction(15, 100)
REQUIRED_SENTENCE_RATIO = Fraction(80, 100)
TOLERATED_SUCCESS_LOSS = Fraction(5, 100)
# The second model stays supported; judging a skill on it was put off until after 2026.1.0-rc.3.
REQUIRED_MODELS = ('opus',)
WAIVED_MODELS = {'sol': 'waived for 2026.1.0-rc.3 by a ruling of the release owner on 29 December 2026'}
SCORED = 'scored'
PASS, FAIL, INVALID, INSUFFICIENT = 'pass', 'fail', 'invalid', 'insufficient-sample'
SEALED = 'held-out-sealed'
# The skill does no damage and does not help either, so it does not ship.
NO_GAIN = 'no-gain-shown'


def trial_key(trial: dict) -> tuple[str, str, str, int]:
    return trial['model'], trial['arm'], trial['task'], trial['run']


def execution_problems(planned: list[dict], trials: list[dict]) -> list[str]:
    """Reasons the campaign proves nothing, whatever its scores say."""
    if not planned or not trials:
        return ['no trials were planned or executed']
    problems = []
    expected, executed = Counter(map(trial_key, planned)), Counter(map(trial_key, trials))
    if max(expected.values()) > 1 or expected != executed:
        problems.append(f'executed trials do not match the plan: {len(trials)} of {len(planned)}')
    failed = [trial for trial in trials if trial['status'] != SCORED]
    if failed:
        problems.append(f'{len(failed)} trials did not run to a score')
    unpaired = {(model, task, run) for model, _, task, run in expected
                if any((model, arm, task, run) not in expected for arm in ARMS)}
    if unpaired:
        problems.append(f'{len(unpaired)} runs have no counterpart in the other arm')
    return problems


def _by_task(trials: list[dict]) -> dict[str, list[dict]]:
    grouped = defaultdict(list)
    for trial in trials:
        grouped[trial['task']].append(trial)
    return dict(sorted(grouped.items()))


def _sentences(trials: list[dict]) -> list[float]:
    return [math.inf if trial['sentencesToDone'] is None else trial['sentencesToDone'] for trial in trials]


def _successes(trials: list[dict]) -> int:
    return sum(trial['success'] for trial in trials)


def _reportable(value: float) -> float | None:
    return None if math.isinf(value) else value


def summarize(trials: list[dict]) -> dict:
    successes, sentences = _successes(trials), _sentences(trials)
    interval = median_interval(sentences)
    return {'runs': len(trials), 'successes': successes, 'successRate': round(successes / len(trials), 4),
            'successInterval95': wilson_interval(successes, len(trials)),
            'medianSentencesToDone': _reportable(statistics.median_low(sentences)),
            'medianSentencesInterval95': interval and list(map(_reportable, interval)),
            'neverDone': sentences.count(math.inf),
            'medianSeconds': round(statistics.median(trial['seconds'] for trial in trials), 1),
            'successesByTask': {task: f'{_successes(runs)}/{len(runs)}' for task, runs in _by_task(trials).items()}}


def sample_problems(trials: list[dict]) -> list[str]:
    """Reasons one arm is too small to support a pass or a gain."""
    tasks = _by_task(trials)
    problems = []
    if len(trials) < MINIMUM_RUNS_PER_ARM:
        problems.append(f'{len(trials)} runs per arm; the comparison needs {MINIMUM_RUNS_PER_ARM}')
    if len(tasks) < MINIMUM_TASKS:
        problems.append(f'{len(tasks)} tasks; the comparison needs {MINIMUM_TASKS}')
    if min(map(len, tasks.values())) < MINIMUM_RUNS_PER_TASK:
        problems.append(f'a task has fewer than {MINIMUM_RUNS_PER_TASK} runs')
    return problems


def compare(baseline: list[dict], treated: list[dict]) -> dict:
    """Both routes to a gain: an effect large enough to matter that chance does not explain."""
    before, after = (Fraction(_successes(arm), len(arm)) for arm in (baseline, treated))
    failure_p = lower_with_treatment_p(*({task: [float(not run['success']) for run in runs]
                                          for task, runs in _by_task(arm).items()} for arm in (baseline, treated)))
    sentence_p = lower_with_treatment_p(*({task: _sentences(runs) for task, runs in _by_task(arm).items()}
                                          for arm in (baseline, treated)))
    median_before, median_after = (statistics.median_low(_sentences(arm)) for arm in (baseline, treated))
    shorter = median_after < math.inf and median_after <= REQUIRED_SENTENCE_RATIO * median_before
    return {'successP': round(failure_p, 6), 'sentencesP': round(sentence_p, 6),
            'moreSuccess': after - before >= REQUIRED_SUCCESS_GAIN and failure_p <= SIGNIFICANCE,
            'fewerSentences': shorter and sentence_p <= SIGNIFICANCE}


def harm_problems(baseline: list[dict], treated: list[dict]) -> list[str]:
    """Success lost with the skill: more than a run or two of noise, or a smaller loss chance does not explain."""
    before, after = (Fraction(_successes(arm), len(arm)) for arm in (baseline, treated))
    success_p = lower_with_treatment_p(*({task: [float(run['success']) for run in runs]
                                          for task, runs in _by_task(arm).items()} for arm in (baseline, treated)))
    if before - after > TOLERATED_SUCCESS_LOSS or (after < before and success_p <= SIGNIFICANCE):
        return [f'the skill does harm: success fell from {float(before):.2f} to {float(after):.2f}']
    return []


def product_signal(baseline: list[dict]) -> dict:
    """What the baseline says about the product, whatever the skill's verdict."""
    clear = Fraction(_successes(baseline), len(baseline)) >= REQUIRED_SUCCESS and not sample_problems(baseline)
    unclear = [task for task, runs in _by_task(baseline).items()
               if Fraction(_successes(runs), len(runs)) < REQUIRED_TASK_SUCCESS]
    return {'clearWithoutSkill': clear, 'tasksUnclearWithoutSkill': unclear}


def skill_problems(baseline: list[dict], treated: list[dict]) -> list[str]:
    """Success shortfalls with the skill, apart from whether it shows a gain."""
    problems = harm_problems(baseline, treated)
    after = Fraction(_successes(treated), len(treated))
    if after < REQUIRED_SUCCESS:
        problems.append(f'success with the skill is {float(after):.2f}, below {float(REQUIRED_SUCCESS):.2f}')
    problems.extend(f'task {task} usually fails with the skill' for task, runs in _by_task(treated).items()
                    if Fraction(_successes(runs), len(runs)) < REQUIRED_TASK_SUCCESS)
    return problems


def _no_gain(baseline: list[dict]) -> str:
    before = Fraction(_successes(baseline), len(baseline))
    if before + REQUIRED_SUCCESS_GAIN > 1:
        return (f'these tasks cannot show a gain in success: {float(before):.0%} succeed without the skill, which leaves no '
                'room for 15 points more, and there were not 20% fewer sentences either. This does not say that the skill '
                'does not help; it takes harder tasks to find out')
    return ('no measurable gain: neither 15 points more success nor 20% fewer sentences, '
            f'significant at {SIGNIFICANCE}')


def judge_model(baseline: list[dict], treated: list[dict]) -> dict:
    result = {WITHOUT_SKILL: summarize(baseline), WITH_SKILL: summarize(treated),
              'successDifference': round((_successes(treated) - _successes(baseline)) / len(treated), 4),
              'successDifferenceInterval95': difference_interval((_successes(baseline), len(baseline)),
                                                                 (_successes(treated), len(treated))),
              'product': product_signal(baseline)}
    if too_small := sample_problems(treated):
        return result | {'verdict': INSUFFICIENT, 'problems': too_small}
    comparison, problems = compare(baseline, treated), skill_problems(baseline, treated)
    verdict = FAIL if problems else PASS
    if not comparison['moreSuccess'] and not comparison['fewerSentences']:
        problems.append(_no_gain(baseline))
        verdict = FAIL if verdict == FAIL else NO_GAIN
    return result | {'comparison': comparison, 'verdict': verdict, 'problems': problems}


def _arms_by_model(trials: list[dict]) -> dict[str, tuple[list[dict], list[dict]]]:
    return {model: tuple([trial for trial in trials if (trial['model'], trial['arm']) == (model, arm)]
                         for arm in (WITHOUT_SKILL, WITH_SKILL))
            for model in sorted({trial['model'] for trial in trials})}


def split_summary(trials: list[dict]) -> dict:
    """Both arms on part of the tasks: too few runs for a verdict, enough to see whether a gain carries over."""
    return {model: dict(zip(ARMS, map(summarize, arms))) for model, arms in _arms_by_model(trials).items()}


def judge(planned: list[dict], trials: list[dict]) -> dict:
    problems = execution_problems(planned, trials)
    if problems:
        return {'verdict': INVALID, 'problems': problems, 'models': {}}
    models = {model: judge_model(*arms) for model, arms in _arms_by_model(trials).items()}
    verdicts = {model['verdict'] for model in models.values()}
    missing = [f'the required model {name} did not run' for name in REQUIRED_MODELS if name not in models]
    verdict = INSUFFICIENT if missing else next((name for name in (INSUFFICIENT, FAIL, NO_GAIN) if name in verdicts), PASS)
    return {'verdict': verdict, 'problems': missing, 'models': models}
