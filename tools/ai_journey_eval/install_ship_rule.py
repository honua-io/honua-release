"""The setup skill ships only as a whole: each part it claims must gain by itself on every required model, and no part
may get worse. Without a required model the answer is `incomplete`, never `pass`.
`pass_rule` says which models are required and why another is not.

  PYTHONPATH=tools python3 -m ai_journey_eval.install_ship_rule --intake DIR --procedure DIR --parameters DIR
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from ai_journey_eval.agents import AGENTS
from ai_journey_eval.pass_rule import FAIL, INSUFFICIENT, PASS, REQUIRED_MODELS, WAIVED_MODELS

CLAIMED_PARTS = ('intake', 'procedure')
PARTS = (*CLAIMED_PARTS, 'parameters')
INCOMPLETE = 'incomplete'
SAME_INPUTS = ('skillSha256', 'templateSha256', 'models')


def ship_problems(reports: dict[str, dict]) -> list[str]:
    """`reports` are revealed reports by part. A part that is good without the skill gives the skill nothing to claim."""
    problems = [f'{part}: the verdict is {reports[part]["verdict"]}, not {PASS}'
                for part in PARTS if reports[part]['verdict'] not in _acceptable_verdicts(reports[part])]
    for part in CLAIMED_PARTS:
        for model, result in reports[part].get('models', {}).items():
            comparison = result.get('comparison', {})
            if not comparison.get('moreSuccess') and not comparison.get('fewerSentences'):
                problems.append(f'{part}: no gain on {model}; drop that part from the skill or improve it')
    return problems


def _acceptable_verdicts(report: dict) -> tuple[str, ...]:
    """A report without a required model has too small a sample by definition; `missing_models` names that gap."""
    return (PASS,) if set(REQUIRED_MODELS) <= set(report.get('models', {})) else (PASS, INSUFFICIENT)


def missing_models(reports: dict[str, dict]) -> list[str]:
    return [f'{part}: no runs on {model}' for part in PARTS for model in REQUIRED_MODELS
            if model not in reports[part].get('models', {})]


def scope() -> str:
    waived = ' '.join(f'{AGENTS[name].model} was not required: {reason}' for name, reason in WAIVED_MODELS.items())
    return f'Required models: {", ".join(AGENTS[name].model for name in REQUIRED_MODELS)}. {waived}'.strip()


def decide(headers: dict[str, dict], reports: dict[str, dict]) -> dict:
    problems, missing = [*input_problems(headers), *ship_problems(reports)], missing_models(reports)
    return {'verdict': FAIL if problems else INCOMPLETE if missing else PASS, 'scope': scope(), 'problems': problems,
            'missing': missing,
            'models': {part: reports[part].get('models', {}) for part in PARTS}}


def input_problems(headers: dict[str, dict]) -> list[str]:
    return [f'the parts differ in {name}' for name in SAME_INPUTS
            if any(headers[part].get(name) != headers[PARTS[0]].get(name) for part in PARTS)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for part in PARTS:
        parser.add_argument(f'--{part}', type=Path, required=True, help='campaign directory with a revealed report')
    directories = vars(parser.parse_args(argv))
    headers, reports = ({part: json.loads((directories[part] / name).read_bytes()) for part in PARTS}
                        for name in ('campaign.json', 'report.json'))
    decision = decide(headers, reports)
    print(json.dumps(decision, indent=2))
    return 0 if decision['verdict'] == PASS else 1


if __name__ == '__main__':
    sys.exit(main())
