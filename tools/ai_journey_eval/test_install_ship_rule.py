import json

import pytest

from ai_journey_eval.install_ship_rule import FAIL, INCOMPLETE, PARTS, REQUIRED_MODELS, decide, main, ship_problems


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
@pytest.mark.parametrize('verdict', ['fail', 'insufficient-sample', 'held-out-sealed'])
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
def test_a_missing_model_is_incomplete_and_never_a_pass(models):
    decision = decide(HEADERS, {part: report(models=models) for part in PARTS})
    assert decision['verdict'] == INCOMPLETE and 'intake: no runs on sol' in decision['missing']
    assert set(decision['models']['intake']) == set(models)


def test_a_failure_is_reported_even_while_a_model_is_missing():
    assert decide(HEADERS, {part: report(gain=False, models=('opus',)) for part in PARTS})['verdict'] == FAIL
