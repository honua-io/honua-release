import json
import shutil

import pytest

from ai_journey_eval import install_ship_rule
from ai_journey_eval.agents import AGENTS
from ai_journey_eval.install_ship_rule import FAIL, INCOMPLETE, PARTS, REQUIRED_MODELS, WAIVED_MODELS, decide, main, ship_problems
from ai_journey_eval.journey import ARMS, WITH_SKILL
from ai_journey_eval.trial_seal import SEAL, seal_campaign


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


@pytest.fixture
def campaigns(tmp_path):
    """Three campaigns as the harness leaves them, in which the agent without the skill never succeeds."""
    planned = [{'model': 'opus', 'arm': arm, 'task': f'task-{task}', 'run': run}
               for arm in ARMS for task in range(15) for run in range(1, 6)]
    for part in PARTS:
        for index, trial in enumerate(planned):
            helped = trial['arm'] == WITH_SKILL
            (tmp_path / part / f'trials/{index}').mkdir(parents=True)
            (tmp_path / part / f'trials/{index}/trial.json').write_text(json.dumps(
                trial | {'status': 'scored', 'success': helped, 'sentencesToDone': 3 if helped else None, 'seconds': 1.0}))
        write(tmp_path / part, 'campaign.json', {'skillSha256': 's', 'templateSha256': 't', 'models': {'opus': 'x'}, 'planned': planned})
        write(tmp_path / part, 'report.json', {'verdict': 'pass'})
    return tmp_path


def write(campaign, name, content):
    (campaign / name).write_text(json.dumps(content))
    seal_campaign(campaign)


def verdict(campaigns, capsys):
    status = main([word for part in PARTS for word in (f'--{part}', str(campaigns / part))])
    decision = json.loads(capsys.readouterr().out)
    assert (status == 0) == (decision['verdict'] == 'pass')
    return decision['verdict']


def test_the_parts_must_have_tested_one_skill(campaigns, capsys):
    assert verdict(campaigns, capsys) == 'pass'
    plan = json.loads((campaigns / 'intake/campaign.json').read_text())
    write(campaigns / 'intake', 'campaign.json', plan | {'skillSha256': 'other'})
    assert verdict(campaigns, capsys) == 'fail'


def test_the_trials_decide_and_not_the_report(campaigns, capsys):
    shutil.rmtree(campaigns / 'intake/trials')
    with pytest.raises(SystemExit, match='changed after the trials ended'):
        verdict(campaigns, capsys)
    seal_campaign(campaigns / 'intake')
    assert verdict(campaigns, capsys) == 'fail'
    (campaigns / 'intake' / SEAL).unlink()
    with pytest.raises(SystemExit, match='no digest list'):
        verdict(campaigns, capsys)


def test_held_out_tasks_must_have_been_revealed(campaigns, capsys):
    write(campaigns / 'intake', 'report.json', {'verdict': 'held-out-sealed'})
    assert verdict(campaigns, capsys) == 'fail'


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
