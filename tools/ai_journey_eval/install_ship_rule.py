"""The setup skill ships only as a whole: each part it claims must gain by itself on every required model, and no part
that ran may get worse. `parameters`, which the skill does not claim, may be left out; the decision then says so.
Without a required model, or with too few runs, the answer is `incomplete`, never `pass`. `pass_rule` says which
models are required and why another is not. The trials decide, not what a report says of them.

  PYTHONPATH=tools python3 -m ai_journey_eval.install_ship_rule --intake DIR... --procedure DIR... [--parameters DIR...]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from ai_journey_eval.agents import AGENTS
from ai_journey_eval.pass_rule import (FAIL, INSUFFICIENT, NO_GAIN, PART_RULES, PASS, REQUIRED_MODELS, SEALED, SHARED_RULE,
                                       WAIVED_MODELS, judge)
from ai_journey_eval.recorded_campaigns import load_campaigns, treated_plans
from ai_journey_eval.trial_seal import PLAN, REPORT, require_unchanged

CLAIMED_PARTS = ('intake', 'procedure')
PARTS = (*CLAIMED_PARTS, 'parameters')
INCOMPLETE = 'incomplete'
SAME_INPUTS = ('skillSha256', 'templateSha256', 'models')


def ship_problems(reports: dict[str, dict]) -> list[str]:
    """`reports` are revealed reports by part. A part that is good without the skill gives the skill nothing to claim."""
    problems = []
    for part, report in reports.items():
        if report['verdict'] == NO_GAIN and part in CLAIMED_PARTS:
            problems.append(f'{part}: no gain; drop that part from the skill or improve it')
        elif report['verdict'] not in (PASS, INSUFFICIENT, NO_GAIN):
            problems.append(f'{part}: the verdict is {report["verdict"]}, not {PASS}')
    return problems


def blocked_problems(plans: dict[str, dict]) -> list[str]:
    """No Honua server runs in these parts, so no server fault can excuse a task."""
    return [f'{part}: left out {", ".join(sorted(plan["blocked"]))} as blocked' for part, plan in plans.items() if plan.get('blocked')]


def rule_problems(plans: dict[str, dict]) -> list[str]:
    """A rule counts only if the campaign declared it before its first trial."""
    return [f'{part}: the campaign did not declare the pass rule of this part before it ran' for part, plan in plans.items()
            if plan.get('passRule') != PART_RULES.get(part, SHARED_RULE).declared()]


def missing_runs(reports: dict[str, dict]) -> list[str]:
    missing = [f'{part}: no runs on {model}' for part in reports for model in REQUIRED_MODELS
               if model not in reports[part].get('models', {})]
    return missing + [f'{part}: too few runs for a verdict' for part in reports if reports[part]['verdict'] == INSUFFICIENT]


def scope() -> str:
    waived = ' '.join(f'{AGENTS[name].model} was not required: {reason}' for name, reason in WAIVED_MODELS.items())
    return f'Required models: {", ".join(AGENTS[name].model for name in REQUIRED_MODELS)}. {waived}'.strip()


def decide(plans: dict[str, dict], reports: dict[str, dict]) -> dict:
    problems, missing = [*input_problems(plans), *rule_problems(plans), *blocked_problems(plans),
                         *ship_problems(reports)], missing_runs(reports)
    return {'verdict': FAIL if problems else INCOMPLETE if missing else PASS, 'scope': scope(), 'problems': problems,
            'missing': missing, 'partsNotRun': [part for part in PARTS if part not in reports],
            'models': {part: result.get('models', {}) for part, result in reports.items()}}


def input_problems(plans: dict[str, dict]) -> list[str]:
    return [f'the parts differ in {name}' for name in SAME_INPUTS
            if any(plan.get(name) != plans[PARTS[0]].get(name) for plan in plans.values())]


def judged_again(campaigns: list[Path]) -> dict:
    """The verdict of the sealed trials, once a revealed report exists: only then may the held-out tasks count.
    `report` writes what it says of several campaigns into the last one."""
    for campaign in campaigns:
        if require_unchanged(campaign) is None:
            raise SystemExit(f'{campaign}: has no digest list, so its trials never finished or were not run by the harness')
        if json.loads((campaign / PLAN).read_bytes()).get('rescoredFrom'):
            raise SystemExit(f'{campaign}: was scored again after its trials, so it cannot decide a release')
    if json.loads((campaigns[-1] / REPORT).read_bytes())['verdict'] == SEALED:
        return {'verdict': SEALED}
    return judge(*load_campaigns(campaigns))


def tested_plan(campaigns: list[Path]) -> dict:
    if not (plans := treated_plans(campaigns)):
        raise SystemExit(f'{campaigns[0]}: no campaign of this part ran the skill')
    return plans[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for part in PARTS:
        parser.add_argument(f'--{part}', type=Path, nargs='+', required=part in CLAIMED_PARTS,
                            help='campaigns of this part, the one with the revealed report last')
    directories = {part: campaigns for part, campaigns in vars(parser.parse_args(argv)).items() if campaigns}
    reports = {part: judged_again(campaigns) for part, campaigns in directories.items()}
    decision = decide({part: tested_plan(campaigns) for part, campaigns in directories.items()}, reports)
    print(json.dumps(decision, indent=2))
    return 0 if decision['verdict'] == PASS else 1


if __name__ == '__main__':
    sys.exit(main())
