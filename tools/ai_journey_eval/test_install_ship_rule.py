import json

import pytest

from ai_journey_eval.install_ship_rule import PARTS, main, ship_problems


def report(verdict='pass', gain=True):
    return {'verdict': verdict, 'models': {'opus': {'comparison': {'moreSuccess': gain, 'fewerSentences': False}}}}


GOOD = {'intake': report(), 'procedure': report(), 'parameters': report(gain=False)}


def test_the_parameters_need_no_gain_but_the_claimed_parts_do():
    assert ship_problems(GOOD) == []
    for part in ('intake', 'procedure'):
        [problem] = ship_problems(GOOD | {part: report(gain=False)})
        assert problem.startswith(f'{part}: no gain')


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
