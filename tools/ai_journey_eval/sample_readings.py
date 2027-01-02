"""How often the reader was wrong in each arm of a real campaign, on a sample that a person labels without seeing the arm.

  PYTHONPATH=tools python3 -m ai_journey_eval.sample_readings draw CAMPAIGN --output SAMPLE_DIR [--per-arm 40]
  PYTHONPATH=tools python3 -m ai_journey_eval.sample_readings compare SAMPLE_DIR

`draw` writes `texts.jsonl`, to be labelled in the format of `reader_labels/` and saved as `labelled.jsonl` with the
`id` of each line kept, and `key.json`, which the person who labels must not open.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import sys

from ai_journey_eval.check_reader import assess, read_labels
from ai_journey_eval.journey import ARMS

SEED = 20270101
PER_ARM = 40
TEXTS, LABELLED, KEY = 'texts.jsonl', 'labelled.jsonl', 'key.json'


def _readings(campaign: Path, arm: str) -> list[dict]:
    trials = [json.loads(path.read_bytes()) for path in sorted(campaign.glob('trials/*/trial.json'))]
    return [reading for trial in trials if trial['arm'] == arm
            for turn in trial['turns'] for reading in turn['observed'].get('readings', ())]


def draw(campaign: Path, output: Path, per_arm: int) -> None:
    chance = random.Random(SEED)
    drawn = []
    for arm in ARMS:
        found = _readings(campaign, arm)
        drawn += [(arm, entry) for entry in chance.sample(found, min(per_arm, len(found)))]
    chance.shuffle(drawn)
    output.mkdir(parents=True)
    texts = [{'id': number, entry['kind']: entry['text'], 'conversation': entry['conversation']}
             for number, (_, entry) in enumerate(drawn)]
    key = [{'arm': arm, 'reading': entry['reading']} for arm, entry in drawn]
    (output / TEXTS).write_text(''.join(json.dumps(text) + '\n' for text in texts), encoding='utf-8')
    (output / KEY).write_text(json.dumps(key), encoding='utf-8')
    print(f'{len(texts)} texts to label in {output / TEXTS}')


def compare(directory: Path) -> dict:
    labels, key = read_labels(directory / LABELLED), json.loads((directory / KEY).read_bytes())
    numbers = [json.loads(line)['id'] for line in (directory / LABELLED).read_text(encoding='utf-8').splitlines()]
    if sorted(numbers) != list(range(len(key))):
        raise SystemExit(f'{LABELLED} must hold every id of {TEXTS} once')
    return {arm: assess([(label, key[number]['reading']) for number, label in zip(numbers, labels)
                         if key[number]['arm'] == arm]) for arm in ARMS}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=('draw', 'compare'))
    parser.add_argument('directory', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--per-arm', type=int, default=PER_ARM)
    arguments = parser.parse_args(argv)
    if arguments.action == 'compare':
        print(json.dumps(compare(arguments.directory), indent=2))
        return 0
    if arguments.output is None:
        parser.error('draw needs --output')
    draw(arguments.directory, arguments.output, arguments.per_arm)
    return 0


if __name__ == '__main__':
    sys.exit(main())
