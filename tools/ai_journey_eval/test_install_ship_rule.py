import json

import pytest

from ai_journey_eval import install_ship_rule
from ai_journey_eval.agents import AGENTS
from ai_journey_eval.install_ship_rule import FAIL, INCOMPLETE, PARTS, REQUIRED_MODELS, WAIVED_MODELS, decide, main, ship_problems


def report(verdict='pass', gain=True, models=REQUIRED_MODELS):
    result = {'comparison': {'moreSuccess': gain, 'fewerSentences': False}}
    return {'verdict': verdict, 'models': {model: result for model in models}}


GOOD = {'intake': report(), 'procedure': report(), 'parameters': report(gain=False)}


def test_the_parameters_need_no_gain_but_the_claimed_parts_do():
    assert ship_problems(GOOD) == []
    for part in ('intake', 'procedure'):
        problems = ship_problems(GOOD | {part: report(gain=False)})
        assert len(problems) == len(REQUIRED_MODELS) and all(problem.startswith(f'{part}: no gain') for problem in problems)


@pytest.mark.parametrize('part', PARTS)
@pytest.mark.parametrize('verdict', ['fail', 'invalid', 'held-out-sealed'])
def test_no_part_carries_another(part, verdict):
    assert ship_problems(GOOD | {part: report(verdict)})


@pytest.mark.parametrize('skill,status', [('same', 0), ('other', 1)])
def test_the_parts_must_have_tested_one_skill(tmp_path, capsys, skill, status):
    arguments = []
    for part in PARTS:
        (tmp_path / part).mkdir()
        header = {'skillSha256': skill if part == 'intake' else 'same', 'templateSha256': 't', 'models': {'opus': 'x'}}
        (tmp_path / part / 'campaign.json').write_text(json.dumps(header))
        (tmp_path / part / 'report.json').write_text(json.dumps(GOOD[part]))
        arguments += [f'--{part}', str(tmp_path / part)]
    assert main(arguments) == status


HEADERS = {part: {'skillSha256': 's'} for part in PARTS}


@pytest.mark.parametrize('models', [('opus',), ()])
def test_a_missing_required_model_is_incomplete_and_never_a_pass(monkeypatch, models):
    monkeypatch.setattr(install_ship_rule, 'REQUIRED_MODELS', ('opus', 'sol'))
    decision = decide(HEADERS, {part: report('insufficient-sample', models=models) for part in PARTS})
    assert decision['verdict'] == INCOMPLETE and 'intake: no runs on sol' in decision['missing']
    assert set(decision['models']['intake']) == set(models)


def test_too_few_runs_are_incomplete_and_no_reason_to_drop_a_part():
    small = {'verdict': 'insufficient-sample', 'models': {'opus': {'verdict': 'insufficient-sample'}}}
    decision = decide(HEADERS, GOOD | {'intake': small})
    assert decision['verdict'] == INCOMPLETE and decision['problems'] == []
    assert decision['missing'] == ['intake: too few runs for a verdict']


def test_a_failure_is_reported_even_while_a_model_is_missing():
    assert decide(HEADERS, {part: report('fail', models=()) for part in PARTS})['verdict'] == FAIL


def test_a_pass_says_which_models_it_covers_and_which_were_waived():
    assert set(REQUIRED_MODELS) | set(WAIVED_MODELS) == set(AGENTS) and not set(REQUIRED_MODELS) & set(WAIVED_MODELS)
    decision = decide(HEADERS, GOOD)
    assert decision['verdict'] == 'pass'
    assert 'Required models: claude-opus-5-6.' in decision['scope'] and 'gpt-6.1-sol was not required' in decision['scope']
