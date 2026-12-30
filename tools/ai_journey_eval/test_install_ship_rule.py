import json
import shutil

import pytest

from ai_journey_eval import install_ship_rule
from ai_journey_eval.agents import AGENTS
from ai_journey_eval.install_ship_rule import FAIL, INCOMPLETE, PARTS, REQUIRED_MODELS, WAIVED_MODELS, decide, main, ship_problems
from ai_journey_eval.journey import ARMS, WITH_SKILL, WITHOUT_SKILL
from ai_journey_eval.pass_rule import NO_GAIN, PART_RULES, SHARED_RULE, rule_code_digest
from ai_journey_eval.trial_seal import SEAL, seal_campaign


def report(verdict='pass', models=REQUIRED_MODELS):
    return {'verdict': verdict, 'models': {model: {} for model in models}}


def rule_of(part):
    return PART_RULES.get(part, SHARED_RULE).declared()


GOOD = {'intake': report(), 'procedure': report(), 'parameters': report(NO_GAIN)}


def test_the_parameters_need_no_gain_but_the_claimed_parts_do():
    assert ship_problems(GOOD) == []
    for part in ('intake', 'procedure'):
        [problem] = ship_problems(GOOD | {part: report(NO_GAIN)})
        assert problem.startswith(f'{part}: no gain')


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
                trial | {'status': 'scored', 'success': helped, 'sentencesToDone': 3 if helped else None, 'seconds': 1.0,
                         'turns': [{'observed': {'needless': 0, 'rounds': 1}}]}))
        write(tmp_path / part, 'campaign.json', {'skillSha256': 's', 'templateSha256': 't', 'models': {'opus': 'x'}, 'planned': planned,
                                               'heldOut': ['task-0'], 'passRule': rule_of(part), 'passRuleSha256': rule_code_digest()})
        write(tmp_path / part, 'report.json', {'verdict': 'pass'})
    return tmp_path


def write(campaign, name, content):
    (campaign / name).write_text(json.dumps(content))
    seal_campaign(campaign)


def decision_on(campaigns, capsys, names=tuple((part, part) for part in PARTS)):
    """`names` pairs each part with the campaign directories it is judged by, separated by spaces."""
    status = main([word for part, directories in names
                   for word in (f'--{part}', *(str(campaigns / name) for name in directories.split()))])
    decision = json.loads(capsys.readouterr().out)
    assert (status == 0) == (decision['verdict'] == 'pass')
    return decision


def verdict(campaigns, capsys):
    return decision_on(campaigns, capsys)['verdict']


CLAIMED = (('intake', 'intake'), ('procedure', 'procedure'))


def test_the_parameters_count_only_when_they_ran(campaigns, capsys):
    decision = decision_on(campaigns, capsys, CLAIMED)
    assert (decision['verdict'], decision['partsNotRun']) == ('pass', ['parameters'])
    lose_every_trial(campaigns / 'parameters')
    assert decision_on(campaigns, capsys)['verdict'] == 'fail'


@pytest.mark.parametrize('part', ['intake', 'procedure'])
def test_a_claimed_part_cannot_be_left_out(campaigns, capsys, part):
    with pytest.raises(SystemExit):
        decision_on(campaigns, capsys, [name for name in CLAIMED if name[0] != part])


def lose_every_trial(campaign):
    for path in campaign.glob('trials/*/trial.json'):
        path.write_text(json.dumps(json.loads(path.read_text()) | {'success': False, 'sentencesToDone': None}))
    seal_campaign(campaign)


def split_by_arm(campaigns, part):
    """The same trials as two campaigns, the arm without the skill apart, as when only the skill changed since."""
    plan = json.loads((campaigns / part / 'campaign.json').read_text())
    for arm in ARMS:
        apart = campaigns / f'{part}-{arm}'
        shutil.copytree(campaigns / part, apart)
        for path in list(apart.glob('trials/*/trial.json')):
            if json.loads(path.read_text())['arm'] != arm:
                shutil.rmtree(path.parent)
        write(apart, 'campaign.json', plan | {'planned': [trial for trial in plan['planned'] if trial['arm'] == arm]})
    return f'{part}-{WITHOUT_SKILL} {part}-{WITH_SKILL}'


def test_a_part_may_be_judged_by_several_campaigns(campaigns, capsys):
    together = split_by_arm(campaigns, 'intake')
    baseline, treated = (campaigns / name for name in together.split())
    write(baseline, 'report.json', {'verdict': 'held-out-sealed'})
    plan = json.loads((baseline / 'campaign.json').read_text())
    write(baseline, 'campaign.json', plan | {'skillSha256': 'an earlier skill'})
    names = (('intake', together), CLAIMED[1])
    assert decision_on(campaigns, capsys, names)['verdict'] == 'pass'
    write(baseline, 'campaign.json', plan | {'taskSetSha256': 'other tasks'})
    with pytest.raises(SystemExit, match='taskSetSha256 differs'):
        decision_on(campaigns, capsys, names)
    write(baseline, 'campaign.json', plan)
    (baseline / 'trials/extra').mkdir()
    (baseline / 'trials/extra/trial.json').write_text('{}')
    with pytest.raises(SystemExit, match='changed after the trials ended'):
        decision_on(campaigns, capsys, names)


def test_a_campaign_that_was_scored_again_decides_no_release(campaigns, capsys):
    together = split_by_arm(campaigns, 'intake')
    baseline = campaigns / together.split()[0]
    plan = json.loads((baseline / 'campaign.json').read_text())
    write(baseline, 'campaign.json', plan | {'rescoredFrom': 'artifacts/first'})
    with pytest.raises(SystemExit, match='was scored again after its trials, so it cannot decide a release'):
        decision_on(campaigns, capsys, (('intake', together), CLAIMED[1]))


def test_a_part_without_a_run_of_the_skill_is_refused(campaigns, capsys):
    baseline, _ = split_by_arm(campaigns, 'intake').split()
    with pytest.raises(SystemExit, match='ran the skill'):
        decision_on(campaigns, capsys, (('intake', baseline), CLAIMED[1]))


def test_the_parts_must_have_tested_one_skill(campaigns, capsys):
    assert verdict(campaigns, capsys) == 'pass'
    plan = json.loads((campaigns / 'intake/campaign.json').read_text())
    write(campaigns / 'intake', 'campaign.json', plan | {'skillSha256': 'other'})
    assert verdict(campaigns, capsys) == 'fail'


def test_a_part_must_have_declared_its_own_rule_before_it_ran(campaigns, capsys):
    plan = json.loads((campaigns / 'intake/campaign.json').read_text())
    write(campaigns / 'intake', 'campaign.json', plan | {'passRule': SHARED_RULE.declared()})
    decision = decision_on(campaigns, capsys)
    assert decision['problems'] == ['intake: the campaign did not declare the pass rule of this part before it ran']


@pytest.mark.parametrize('part', PARTS)
def test_changed_rule_code_ships_nothing(campaigns, capsys, part):
    plan = json.loads((campaigns / part / 'campaign.json').read_text())
    write(campaigns / part, 'campaign.json', plan | {'passRuleSha256': 'other code'})
    assert verdict(campaigns, capsys) == 'fail'


def test_a_part_that_left_a_task_out_as_blocked_does_not_ship(campaigns, capsys):
    plan = json.loads((campaigns / 'intake/campaign.json').read_text())
    write(campaigns / 'intake', 'campaign.json', plan | {'blocked': {'task-99': 'honua-server#1'}})
    assert decision_on(campaigns, capsys)['problems'] == ['intake: left out task-99 as blocked']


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


HEADERS = {part: {'skillSha256': 's', 'passRule': rule_of(part)} for part in PARTS}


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
