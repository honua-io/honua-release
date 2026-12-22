import json

import pytest

from ai_journey_eval.__main__ import main
from ai_journey_eval.journey import ARMS, WITH_SKILL, WITHOUT_SKILL

IDENTITY = {'taskSetSha256': 't', 'templateSha256': 'i', 'models': {'opus': 'm'}, 'cliVersions': {'claude': '1'}}


@pytest.fixture
def finished_run(tmp_path):
    def write(name, arms, **changes):
        planned = [{'model': 'opus', 'arm': arm, 'task': f'task-{task}', 'run': run}
                   for arm in arms for task in range(15) for run in range(1, 6)]
        directory = tmp_path / name
        for index, trial in enumerate(planned):
            (directory / f'trials/{index}').mkdir(parents=True)
            sentences = 3 if trial['arm'] == WITH_SKILL else 5
            (directory / f'trials/{index}/trial.json').write_text(json.dumps(
                trial | {'status': 'scored', 'success': True, 'sentencesToDone': sentences, 'seconds': 1.0}))
        header = IDENTITY | {'skillSha256': 's', 'planned': planned} | changes
        (directory / 'campaign.json').write_text(json.dumps(header))
        return str(directory)
    return write


def test_exit_status_follows_the_verdict(finished_run):
    complete = finished_run('complete', ARMS)
    assert main(['report', complete]) == 0
    assert main(['report', finished_run('treated-only', [WITH_SKILL])]) == 1


def test_a_baseline_combines_with_a_later_run_of_a_changed_skill(finished_run):
    baseline = finished_run('baseline', [WITHOUT_SKILL], skillSha256='earlier')
    assert main(['report', baseline, finished_run('changed', [WITH_SKILL], skillSha256='later')]) == 0


@pytest.mark.parametrize('field', ['taskSetSha256', 'templateSha256', 'models', 'cliVersions', 'skillSha256'])
def test_runs_that_differ_are_not_combined(finished_run, field):
    first = finished_run('first', ARMS)
    with pytest.raises(SystemExit, match=f'{field} differs'):
        main(['report', first, finished_run('second', [WITH_SKILL], **{field: 'other'})])


def test_a_trial_that_left_no_record_is_not_ignored(finished_run, tmp_path):
    directory = finished_run('partial', ARMS)
    (tmp_path / 'partial/trials/0/trial.json').unlink()
    assert main(['report', directory]) == 1
