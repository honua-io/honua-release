"""Score recorded answers again after a scorer or expectation fix."""
from __future__ import annotations

from ai_journey_eval.journey import JourneyPart, Task, count_sentences
from ai_journey_eval.pass_rule import SCORED


def rescore_trial(record: dict, tasks: dict[str, Task], part: JourneyPart) -> dict:
    """A conversation that now ends earlier is cut there; one whose last answer now fails counts as never done."""
    if record['status'] != SCORED:
        return record
    task = tasks.get(record['task'])
    if task is None or record['turns'][0]['message'] != task.opening:
        raise ValueError(f'{record["task"]}: the agent saw a different task; run it again')
    turns, sentences = [], 0
    for turn in record['turns']:
        failed = [check.name for check in part.score(task, turn['answer']) if not check.passed]
        turns.append(turn | {'passed': not failed, 'failedChecks': failed})
        sentences += count_sentences(turn['message'])
        if not failed:
            break
    return record | {'turns': turns, 'success': turns[0]['passed'],
                     'sentencesToDone': sentences if turns[-1]['passed'] else None}
