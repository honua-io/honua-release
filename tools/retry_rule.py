"""A failed gate attempt is retried once, only for a fault of the rig or of AWS, and both attempts are shown.

The failed attempt's own record must explain everything that went wrong in it. Nobody's word excuses an attempt.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

REFUSED_CALL_FIELDS = ('called', 'code', 'at', 'refusal')


@dataclass(frozen=True)
class Attempt:
    """One attempt at a case. `fault` says which rig or AWS fault its record proves, or None."""
    run: str
    problem: str | None = None
    fault: str | None = None


@dataclass(frozen=True)
class Outcome:
    problem: str | None = None
    retry: dict | None = None


def outcome(attempts: Sequence[Attempt]) -> Outcome:
    """What all attempts of a candidate, oldest first, say about a case together."""
    failed = [attempt for attempt in attempts if attempt.problem is not None]
    if not failed:
        return Outcome()
    first, latest = failed[0], attempts[-1]
    if len(failed) > 1:
        return Outcome(f'{len(failed)} attempts did not pass and only one can be retried: '
                       + '; '.join(f'{attempt.run}: {attempt.problem}' for attempt in failed))
    if first.fault is None:
        return Outcome(f'{first.run} did not pass and its record proves no fault of the rig or of AWS: {first.problem}')
    if first is latest:
        return Outcome(f'{first.problem} ({first.fault}; one full retry is allowed)')
    return Outcome(retry={'failedRun': first.run, 'problem': first.problem, 'fault': first.fault, 'retryRun': latest.run})


def _is_made_of(text: object, known: Sequence[str]) -> bool:
    if not isinstance(text, str) or not text.strip('; '):
        return False
    for said in sorted(known, key=len, reverse=True):
        text = text.replace(said, '')
    return not text.strip('; ')


def refused_call_fault(problems: object, refused_calls: object) -> str | None:
    """The refused AWS calls that explain every problem word for word, or None when anything is left over."""
    if not isinstance(problems, list) or not problems or not isinstance(refused_calls, list) or not refused_calls:
        return None
    if not all(isinstance(call, dict) and all(isinstance(call.get(name), str) and call[name].strip()
                                              for name in REFUSED_CALL_FIELDS) for call in refused_calls):
        return None
    known = [said for call in refused_calls for said in (call['refusal'], call.get('error')) if isinstance(said, str)]
    if not all(_is_made_of(problem, known) for problem in problems):
        return None
    return 'AWS refused ' + ', '.join(f'{call["called"]} with {call["code"]} at {call["at"]}' for call in refused_calls)


def unstarted_job_fault(jobs: Sequence[dict]) -> str | None:
    """The jobs GitHub failed before they ran one step, when nothing else in the run went wrong. They tested nothing."""
    unsuccessful = [job for job in jobs if job.get('conclusion') not in ('success', 'skipped')]
    if not unsuccessful or any(job.get('conclusion') != 'failure' or job.get('steps') != [] for job in unsuccessful):
        return None
    return 'GitHub started no step of ' + ', '.join(str(job.get('name')) for job in unsuccessful)
