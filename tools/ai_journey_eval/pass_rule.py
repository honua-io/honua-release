"""The pass rule: whether a skill earns its place, decided from trial records alone."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from fractions import Fraction
import hashlib
import math
from pathlib import Path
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
MORE_SUCCESS, FEWER_SENTENCES = 'moreSuccess', 'fewerSentences'
SUCCESS_GAIN_WORDS, SENTENCE_GAIN_WORDS = '15 points more success', '20% fewer sentences'


@dataclass(frozen=True)
class InterviewLimits:
    """What questions may cost the customer. An arm that asks nothing asks nothing needless, so the floor keeps it from
    setting a bar of zero."""
    needless_floor: float = 0.5
    rounds: int = 2
    share_within_rounds: float = 0.9


@dataclass(frozen=True)
class PassRule:
    """What one part demands beyond the demands on every part."""
    gains: tuple[str, ...] = (MORE_SUCCESS, FEWER_SENTENCES)
    held_out_gain: bool = False
    interview: InterviewLimits | None = None

    def declared(self) -> dict:
        """The whole rule as a campaign states it before its first trial."""
        return {'requiredSuccess': float(REQUIRED_SUCCESS), 'requiredTaskSuccess': round(float(REQUIRED_TASK_SUCCESS), 4),
                'requiredSuccessGain': float(REQUIRED_SUCCESS_GAIN), 'requiredSentenceRatio': float(REQUIRED_SENTENCE_RATIO),
                'toleratedSuccessLoss': float(TOLERATED_SUCCESS_LOSS), 'significance': SIGNIFICANCE,
                'minimumRunsPerArm': MINIMUM_RUNS_PER_ARM, 'minimumRunsPerTask': MINIMUM_RUNS_PER_TASK,
                'minimumTasks': MINIMUM_TASKS, 'requiredModels': list(REQUIRED_MODELS), **asdict(self), 'gains': list(self.gains)}


SHARED_RULE = PassRule()
# Whoever installs has to ask, so an interview earns nothing by being short; it must not be a burden either.
PART_RULES = {'intake': PassRule((MORE_SUCCESS,), held_out_gain=True, interview=InterviewLimits())}
# Tasks kept because agents failed them would go better a second time without any skill.
CHOSEN_TASKS_RULE = PassRule(held_out_gain=True)


RULE_CODE = tuple(Path(__file__).with_name(name) for name in (
    'pass_rule.py', 'sample_statistics.py', 'recorded_campaigns.py', 'install_ship_rule.py'))
OTHER_CODE = ('campaign.json does not hold the digest of the pass-rule code in use, so the rule may have changed after the trials; '
              'judge the campaign with the code that ran it')


def rule_code_digest() -> str:
    return 'sha256:' + hashlib.sha256(b'\0'.join(path.read_bytes() for path in RULE_CODE)).hexdigest()


@dataclass(frozen=True)
class Terms:
    """How a campaign is judged, as it declared before its first trial. `taught` tasks were written to match what the skill
    teaches: they show that it works, and not that it is better."""
    rule: PassRule = SHARED_RULE
    held_out: frozenset[str] = frozenset()
    taught: frozenset[str] = frozenset()
    same_code: bool = True

    @classmethod
    def of(cls, plan: dict) -> Terms:
        """A campaign from before the rules were declared is judged by the shared one."""
        declared = plan.get('passRule', SHARED_RULE.declared())
        rule = next((rule for rule in (SHARED_RULE, CHOSEN_TASKS_RULE, *PART_RULES.values()) if rule.declared() == declared), None)
        if rule is None:
            raise SystemExit('the campaign declared another pass rule than the ones in use; judge it with the code that ran it')
        return cls(rule, frozenset(plan.get('heldOut', ())), frozenset(plan.get('taught', ())),
                   plan.get('passRuleSha256') == rule_code_digest())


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
            MORE_SUCCESS: after - before >= REQUIRED_SUCCESS_GAIN and failure_p <= SIGNIFICANCE,
            FEWER_SENTENCES: shorter and sentence_p <= SIGNIFICANCE}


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


def _no_gain(baseline: list[dict], rule: PassRule) -> str:
    before = Fraction(_successes(baseline), len(baseline))
    sentences_count = FEWER_SENTENCES in rule.gains
    if before + REQUIRED_SUCCESS_GAIN > 1:
        shorter = f', and there were not {SENTENCE_GAIN_WORDS} either' if sentences_count else ''
        return (f'these tasks cannot show a gain in success: {float(before):.0%} succeed without the skill, which leaves no '
                f'room for {SUCCESS_GAIN_WORDS}{shorter}. This does not say that the skill does not help; it takes harder tasks to '
                'find out')
    wanted = f'neither {SUCCESS_GAIN_WORDS} nor {SENTENCE_GAIN_WORDS}' if sentences_count else f'not {SUCCESS_GAIN_WORDS}'
    return f'no measurable gain: {wanted}, significant at {SIGNIFICANCE}'


def held_out_gain_problems(baseline: list[dict], treated: list[dict], held_out: frozenset[str]) -> list[str]:
    """The skill was improved on the other tasks. These are too few for a test of significance."""
    before, after = ([trial for trial in arm if trial['task'] in held_out] for arm in (baseline, treated))
    if not before or not after:
        return ['no held-out task ran, so nothing shows that the gain carries over']
    gain = Fraction(_successes(after), len(after)) - Fraction(_successes(before), len(before))
    if gain < REQUIRED_SUCCESS_GAIN:
        return [f'success on the held-out tasks differs by {float(gain) * 100:.0f} points, not by at least 15']
    return []


def _carries_over(baseline: list[dict], treated: list[dict], terms: Terms) -> list[str]:
    """On the held-out tasks, and if some of those are taught, on the others alone."""
    problems = held_out_gain_problems(baseline, treated, terms.held_out)
    if problems or not terms.held_out & terms.taught:
        return problems
    return [f'without the held-out tasks that the skill answers: {problem}'
            for problem in held_out_gain_problems(baseline, treated, terms.held_out - terms.taught)]


def first_interview(trial: dict) -> dict | None:
    """What was observed when the first answer was judged, or None if the trial ended before that."""
    return next((turn['observed'] for turn in trial['turns'] if turn.get('judged', True)), None)


def interview_costs(trials: list[dict], limits: InterviewLimits) -> dict:
    """An interview that never came to a decision was not finished within any number of rounds."""
    held = [interview for trial in trials if (interview := first_interview(trial)) is not None]
    return {'needlessPerInterview': sum(item['needless'] for item in held) / max(len(held), 1),
            'shareWithinRounds': sum(item['rounds'] <= limits.rounds for item in held) / len(trials)}


def interview_problems(costs: dict[str, dict], limits: InterviewLimits) -> list[str]:
    before, after = costs[WITHOUT_SKILL], costs[WITH_SKILL]
    problems = []
    if after['needlessPerInterview'] > max(before['needlessPerInterview'], limits.needless_floor):
        problems.append(f'{after["needlessPerInterview"]:.2f} needless questions in an interview with the skill, '
                        f'{before["needlessPerInterview"]:.2f} without it; up to {limits.needless_floor} is always allowed')
    if after['shareWithinRounds'] < limits.share_within_rounds:
        problems.append(f'{after["shareWithinRounds"]:.0%} of the interviews with the skill ended within {limits.rounds} rounds, '
                        f'fewer than {limits.share_within_rounds:.0%}')
    return problems


def gains(baseline: list[dict], treated: list[dict], terms: Terms) -> dict[str, dict]:
    """The comparison on all tasks and, if some are taught, on the others alone. A gain has to show in each."""
    compared = {'comparison': (baseline, treated)}
    if terms.taught:
        compared['comparisonWithoutTaughtTasks'] = tuple(
            [trial for trial in arm if trial['task'] not in terms.taught] for arm in (baseline, treated))
    return {name: _compared(*arms) for name, arms in compared.items()}


def _compared(baseline: list[dict], treated: list[dict]) -> dict:
    if not baseline or not treated:
        return {'runs': 0, MORE_SUCCESS: False, FEWER_SENTENCES: False}
    return {'runs': len(treated), 'successDifference': round((_successes(treated) - _successes(baseline)) / len(treated), 4)
            } | compare(baseline, treated)


def _gain_problems(baseline: list[dict], treated: list[dict], terms: Terms) -> list[str]:
    all_tasks, *others = [any(compared[name] for name in terms.rule.gains) for compared in gains(baseline, treated, terms).values()]
    return [*([] if all_tasks else [_no_gain(baseline, terms.rule)]),
            *(['the gain does not hold without the tasks written to match the skill: ' + ', '.join(sorted(terms.taught))]
              if all_tasks and not all(others) else []),
            *(_carries_over(baseline, treated, terms) if terms.rule.held_out_gain else [])]


def judge_model(baseline: list[dict], treated: list[dict], terms: Terms) -> dict:
    result = {WITHOUT_SKILL: summarize(baseline), WITH_SKILL: summarize(treated),
              'successDifference': round((_successes(treated) - _successes(baseline)) / len(treated), 4),
              'successDifferenceInterval95': difference_interval((_successes(baseline), len(baseline)),
                                                                 (_successes(treated), len(treated))),
              'product': product_signal(baseline)}
    if too_small := sample_problems(treated):
        return result | {'verdict': INSUFFICIENT, 'problems': too_small}
    problems = skill_problems(baseline, treated)
    if limits := terms.rule.interview:
        result['interviews'] = {arm: interview_costs(trials, limits) for arm, trials in ((WITHOUT_SKILL, baseline), (WITH_SKILL, treated))}
        problems += interview_problems(result['interviews'], limits)
    without_gain = _gain_problems(baseline, treated, terms)
    return result | gains(baseline, treated, terms) | {'problems': problems + without_gain,
                     'verdict': FAIL if problems else NO_GAIN if without_gain else PASS}


def _arms_by_model(trials: list[dict]) -> dict[str, tuple[list[dict], list[dict]]]:
    return {model: tuple([trial for trial in trials if (trial['model'], trial['arm']) == (model, arm)]
                         for arm in (WITHOUT_SKILL, WITH_SKILL))
            for model in sorted({trial['model'] for trial in trials})}


def split_summary(trials: list[dict]) -> dict:
    """Both arms on part of the tasks: too few runs for a verdict, enough to see whether a gain carries over."""
    return {model: dict(zip(ARMS, map(summarize, arms))) for model, arms in _arms_by_model(trials).items()}


def judge(planned: list[dict], trials: list[dict], terms: Terms = Terms()) -> dict:
    problems = execution_problems(planned, trials)
    if problems:
        return {'verdict': INVALID, 'problems': problems, 'models': {}}
    models = {model: judge_model(*arms, terms) for model, arms in _arms_by_model(trials).items()}
    verdicts = {model['verdict'] for model in models.values()}
    missing = [f'the required model {name} did not run' for name in REQUIRED_MODELS if name not in models]
    verdict = INSUFFICIENT if missing else next((name for name in (INSUFFICIENT, FAIL, NO_GAIN) if name in verdicts), PASS)
    problems = [*missing, *([] if terms.same_code else [OTHER_CODE])]
    if not terms.same_code and verdict in (PASS, NO_GAIN):
        verdict = INVALID
    return {'verdict': verdict, 'problems': problems, 'passRule': terms.rule.declared(), 'models': models}
