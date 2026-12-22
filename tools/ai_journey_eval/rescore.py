"""Score recorded answers again after a scorer or expectation fix."""
from __future__ import annotations

from ai_journey_eval.campaign import MAX_CORRECTIONS, corrections
from ai_journey_eval.journey import JourneyPart, Task, count_sentences
from ai_journey_eval.pass_rule import SCORED

NEEDS_NEW_RUN = 'needs-new-run'


def rescore_trial(record: dict, tasks: dict[str, Task], part: JourneyPart) -> dict:
    """Usable only while the agent was told what the new scoring would have told it; otherwise the trial is void."""
    if record['status'] != SCORED:
        return record
    task = tasks.get(record['task'])
    if task is None or record['turns'][0]['message'] != task.opening:
        raise ValueError(f'{record["task"]}: the agent saw a different task; run it again')
    turns, expected_message = [], task.opening
    for turn in record['turns']:
        if turn['message'] != expected_message:
            return record | {'status': NEEDS_NEW_RUN, 'success': False, 'sentencesToDone': None}
        checks = part.score(task, turn['answer'])
        failed = [check.name for check in checks if not check.passed]
        turns.append(turn | {'passed': not failed, 'failedChecks': failed})
        if not failed:
            break
        expected_message = corrections(checks)
    done = turns[-1]['passed']
    if not done and len(turns) <= MAX_CORRECTIONS:
        return record | {'status': NEEDS_NEW_RUN, 'success': False, 'sentencesToDone': None}
    return record | {'turns': turns, 'success': turns[0]['passed'],
                     'sentencesToDone': sum(count_sentences(turn['message']) for turn in turns) if done else None}
