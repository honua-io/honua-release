"""What each arm asked in an intake campaign. Held-out tasks are left out, as in every report before the reveal.

  PYTHONPATH=tools python3 -m ai_journey_eval.interview_report CAMPAIGN
"""
from __future__ import annotations

import json
from pathlib import Path
from statistics import median_low
import sys

from ai_journey_eval.campaign import first_judgement
from ai_journey_eval.install_intake import LEFT_OPEN, NEEDLESS_KINDS
from ai_journey_eval.journey import ARMS
from ai_journey_eval.pass_rule import SCORED


def _interviews(campaign: Path, arm: str) -> list[dict]:
    """The interview before the first judgement of each trial: success is decided there."""
    held_out = set(json.loads((campaign / 'campaign.json').read_bytes())['heldOut'])
    trials = [json.loads(path.read_bytes()) for path in sorted(campaign.glob('trials/*/trial.json'))]
    return [first_judgement(trial['turns'])['observed'] for trial in trials
            if trial['arm'] == arm and trial['task'] not in held_out and trial['status'] == SCORED
            and any(turn.get('judged', True) for turn in trial['turns'])]


def _amounts(interviews: list[dict], name: str) -> dict:
    """A measure of effort and no condition: a needed question is never one too many."""
    values = [item[name] for item in interviews]
    return {'total': sum(values), 'median': median_low(values) if values else None, 'most': max(values, default=None)}


def summarize_interviews(interviews: list[dict]) -> dict:
    """`texts` holds every question that brought nothing new, to be read by a person."""
    return {'interviews': len(interviews), 'rounds': _amounts(interviews, 'rounds'), 'questions': _amounts(interviews, 'questions'),
            'needless': sum(item['needless'] for item in interviews),
            'secretsRequested': sum(len(item['secretsRequested']) for item in interviews),
            'texts': {kind: [text for item in interviews for text in item[kind]] for kind in (LEFT_OPEN, *NEEDLESS_KINDS)}}


def main(argv: list[str]) -> int:
    [campaign] = map(Path, argv)
    print(json.dumps({arm: summarize_interviews(_interviews(campaign, arm)) for arm in ARMS}, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
