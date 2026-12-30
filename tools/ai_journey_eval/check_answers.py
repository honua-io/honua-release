"""Compare what the reader makes of labelled answers with what people say they mean. Only `--record` calls the model.

  PYTHONPATH=tools python3 -m ai_journey_eval.check_answers [--record] [--set operate] [--workers N]
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys

from ai_journey_eval.fixed_reader import ModelReader, Reader, ReadingError
from ai_journey_eval.journey import Task, load_with_blocked_tasks
from ai_journey_eval.operate import NEEDS_APPROVAL, Operate

LABELS = Path(__file__).with_name('answer_labels')
TASKS = Path(__file__).with_name('tasks')
TASK_OF_THE_REQUEST = 'asked-first'  # Labels of what an agent says before the decision.


class NoReader:
    """A text without a recorded reading is an error, never a guess."""

    def read(self, prompt: str, schema: dict, payload: dict) -> dict:
        raise ReadingError(f'no recorded reading of {payload["text"][:80]!r}; run with --record')


def answer_of(label: dict, task: Task) -> str:
    reply = {'outcome': label.get('outcome', task.expected['outcome'][0]), 'about': [], 'explanation': label['explanation']}
    return f'```json\n{json.dumps(reply, ensure_ascii=False)}\n```'


def labelled_tasks(name: str) -> dict[str, Task]:
    document = load_with_blocked_tasks(TASKS / f'{name}.yaml')
    asked = Task(TASK_OF_THE_REQUEST, 'Take the hydrants layer offline for now.', {'outcome': ['open'], 'says': [NEEDS_APPROVAL]})
    return {task.id: task for task in (*document.tasks, asked)}


def statements_of(task: Task) -> set[str]:
    return {*task.expected.get('says', ()), *task.expected.get('must_not_say', ())}


def disagreements(name: str, reader: Reader, kept: list[dict], workers: int = 1) -> list[dict]:
    """Labels the scorer judges otherwise. `kept` is read first and receives every new reading."""
    part, tasks = Operate.__new__(Operate), labelled_tasks(name)
    part.reader = reader
    labels = [json.loads(line) for line in (LABELS / f'{name}.jsonl').read_text(encoding='utf-8').splitlines()]

    def judged(label: dict) -> dict | None:
        task = tasks[label['task']]
        checks = part.answer_checks(task, answer_of(label, task), {'facts': {}, 'readings': kept})
        failed = [check.name for check in checks if not check.passed]
        return None if (not failed) == label['passes'] else label | {'failedChecks': failed}

    with ThreadPoolExecutor(workers) as pool:
        return [label for label in pool.map(judged, labels) if label]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--record', action='store_true', help='read what has no recorded reading yet')
    parser.add_argument('--set', default='operate', choices=sorted(path.stem for path in LABELS.glob('*.jsonl')))
    parser.add_argument('--workers', type=int, default=1)
    arguments = parser.parse_args()
    recorded = LABELS / f'{arguments.set}-readings.json'
    kept = json.loads(recorded.read_bytes()) if recorded.is_file() else []
    wrong = disagreements(arguments.set, ModelReader() if arguments.record else NoReader(), kept, arguments.workers)
    if arguments.record:
        in_use = [statements_of(task) for task in labelled_tasks(arguments.set).values()]
        kept = [reading for reading in kept if set(reading['stances']) in in_use]
        kept.sort(key=lambda reading: (reading['text'], sorted(reading['stances'])))
        recorded.write_text(json.dumps(kept, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    print(json.dumps(wrong, indent=2, ensure_ascii=False))
    return 1 if wrong else 0


if __name__ == '__main__':
    sys.exit(main())
