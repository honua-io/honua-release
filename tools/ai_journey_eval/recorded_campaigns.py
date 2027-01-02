"""Finished campaigns of one part, read together: more runs of the same tasks, or the two arms run apart."""
from __future__ import annotations

import json
from pathlib import Path

from ai_journey_eval.journey import ARMS, WITH_SKILL
from ai_journey_eval.pass_rule import CHOSEN_TASKS_RULE, Terms
from ai_journey_eval.trial_seal import PLAN

SHARED_IDENTITY = ('taskSetSha256', 'templateSha256', 'operatorScriptsSha256', 'serverImage', 'installedServer', 'scorerSha256',
                   'answerContract', 'passRule', 'passRuleSha256', 'heldOut', 'taught', 'models', 'cliVersions')


def treated_plans(directories: list[Path]) -> list[dict]:
    """The plans that ran the skill. A campaign of the other arm alone says nothing about which skill was tested."""
    plans = [json.loads((directory / PLAN).read_bytes()) for directory in directories]
    return [plan for plan in plans if any(trial['arm'] == WITH_SKILL for trial in plan['planned'])]


def load_campaigns(directories: list[Path]) -> tuple[list[dict], list[dict], Terms]:
    """Planned trials, recorded trials and the declared terms of campaigns that measured the same thing."""
    plans = [json.loads((directory / PLAN).read_bytes()) for directory in directories]
    for compared, fields in ((plans, SHARED_IDENTITY), (treated_plans(directories), ('skillSha256',))):
        for field in fields:
            if any(plan.get(field) != compared[0].get(field) for plan in compared):
                raise SystemExit(f'the runs are not comparable: {field} differs')
    trials = [json.loads(path.read_bytes()) for directory in directories
              for path in sorted(directory.glob('trials/*/trial.json'))]
    planned = [trial for plan in plans for trial in plan['planned']]
    terms = Terms.of(plans[0])
    if terms.rule == CHOSEN_TASKS_RULE and len(plans) > 1 and any({trial['arm'] for trial in plan['planned']} != set(ARMS) for plan in plans):
        raise SystemExit('one of these campaigns ran a single arm. Runs that chose the tasks count for nothing else, so both '
                         'arms have to run together')
    return planned, trials, terms
