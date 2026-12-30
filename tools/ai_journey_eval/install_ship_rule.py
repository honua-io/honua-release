"""The setup skill ships only as a whole: each part it claims must gain by itself on every required model, and no part
may get worse. Without a required model, or with too few runs, the answer is `incomplete`, never `pass`.
`pass_rule` says which models are required and why another is not. The trials decide, not what a report says of them.

  PYTHONPATH=tools python3 -m ai_journey_eval.install_ship_rule --intake DIR --procedure DIR --parameters DIR
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from ai_journey_eval.agents import AGENTS
from ai_journey_eval.pass_rule import FAIL, INSUFFICIENT, PASS, REQUIRED_MODELS, SEALED, WAIVED_MODELS, judge
from ai_journey_eval.trial_seal import PLAN, REPORT, require_unchanged

CLAIMED_PARTS = ('intake', 'procedure')
PARTS = (*CLAIMED_PARTS, 'parameters')
INCOMPLETE = 'incomplete'
SAME_INPUTS = ('skillSha256', 'templateSha256', 'models')


def ship_problems(reports: dict[str, dict]) -> list[str]:
    """`reports` are revealed reports by part. A part that is good without the skill gives the skill nothing to claim."""
    problems = [f'{part}: the verdict is {reports[part]["verdict"]}, not {PASS}'
                for part in PARTS if reports[part]['verdict'] not in (PASS, INSUFFICIENT)]
    for part in CLAIMED_PARTS:
        for model, result in reports[part].get('models', {}).items():
            comparison = result.get('comparison', {})
            if result.get('verdict') != INSUFFICIENT and not comparison.get('moreSuccess') and not comparison.get('fewerSentences'):
                problems.append(f'{part}: no gain on {model}; drop that part from the skill or improve it')
    return problems


def missing_runs(reports: dict[str, dict]) -> list[str]:
    missing = [f'{part}: no runs on {model}' for part in PARTS for model in REQUIRED_MODELS
               if model not in reports[part].get('models', {})]
    return missing + [f'{part}: too few runs for a verdict' for part in PARTS if reports[part]['verdict'] == INSUFFICIENT]


def scope() -> str:
    waived = ' '.join(f'{AGENTS[name].model} was not required: {reason}' for name, reason in WAIVED_MODELS.items())
    return f'Required models: {", ".join(AGENTS[name].model for name in REQUIRED_MODELS)}. {waived}'.strip()


def decide(headers: dict[str, dict], reports: dict[str, dict]) -> dict:
    problems, missing = [*input_problems(headers), *ship_problems(reports)], missing_runs(reports)
    return {'verdict': FAIL if problems else INCOMPLETE if missing else PASS, 'scope': scope(), 'problems': problems,
            'missing': missing,
            'models': {part: reports[part].get('models', {}) for part in PARTS}}


def input_problems(headers: dict[str, dict]) -> list[str]:
    return [f'the parts differ in {name}' for name in SAME_INPUTS
            if any(headers[part].get(name) != headers[PARTS[0]].get(name) for part in PARTS)]


def judged_again(campaign: Path) -> dict:
    """The verdict of the sealed trials, once a revealed report exists: only then may the held-out tasks count."""
    if require_unchanged(campaign) is None:
        raise SystemExit(f'{campaign}: has no digest list, so its trials never finished or were not run by the harness')
    if json.loads((campaign / REPORT).read_bytes())['verdict'] == SEALED:
        return {'verdict': SEALED}
    trials = [json.loads(path.read_bytes()) for path in sorted(campaign.glob('trials/*/trial.json'))]
    return judge(json.loads((campaign / PLAN).read_bytes())['planned'], trials)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for part in PARTS:
        parser.add_argument(f'--{part}', type=Path, required=True, help='campaign directory with a revealed report')
    directories = vars(parser.parse_args(argv))
    reports = {part: judged_again(directories[part]) for part in PARTS}
    headers = {part: json.loads((directories[part] / PLAN).read_bytes()) for part in PARTS}
    decision = decide(headers, reports)
    print(json.dumps(decision, indent=2))
    return 0 if decision['verdict'] == PASS else 1


if __name__ == '__main__':
    sys.exit(main())
