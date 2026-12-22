"""Score recorded answers again after a scorer or expectation fix."""
from __future__ import annotations

from ai_journey_eval.campaign import MAX_CORRECTIONS, corrections, first_judgement
from ai_journey_eval.journey import JourneyPart, Task, count_sentences
from ai_journey_eval.pass_rule import SCORED

NEEDS_NEW_RUN = 'needs-new-run'


def rescore_trial(record: dict, tasks: dict[str, Task], part: JourneyPart) -> dict:
    """Usable only while the agent was told what the new scoring would have told it; otherwise the trial is void."""
    if record['status'] != SCORED or record.get('timedOut'):
        return record
    task = tasks.get(record['task'])
    if (task is None or record['turns'][0]['message'] != task.opening
            or record.get('setup', {}) != task.setup):
        raise ValueError(f'{record["task"]}: the agent saw a different task; run it again')
    turns, expected_message, judged = [], task.opening, 0
    for turn in record['turns']:
        if expected_message is not None and turn['message'] != expected_message:
            return record | {'status': NEEDS_NEW_RUN, 'success': False, 'sentencesToDone': None}
        if not turn.get('judged', True):
            turns.append(turn)
            expected_message = None
            continue
        checks = part.score(task, turn['answer'], turn.get('observed', {}))
        failed = [check.name for check in checks if not check.passed]
        turns.append(turn | {'passed': not failed, 'failedChecks': failed})
        judged += 1
        if not failed:
            break
        expected_message = corrections(checks)
    done = turns[-1]['passed']
    if not done and judged <= MAX_CORRECTIONS:
        return record | {'status': NEEDS_NEW_RUN, 'success': False, 'sentencesToDone': None}
    return record | {'turns': turns, 'success': first_judgement(turns)['passed'],
                     'sentencesToDone': sum(count_sentences(turn['message']) for turn in turns) if done else None}
