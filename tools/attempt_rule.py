"""What the runs of a release gate say together about one server, whichever gate asks.

- Every attempt counts. A run missing from GitHub's numbering is a gap, and a gap is red.
- An attempt that never began its work is no attempt. It is listed with who started it and why it did not begin.
- A failure follows the server to every later candidate with the same image or the same source commit.
- One failed attempt of a case may be repeated, only when a record proves a fault of the rig or of AWS that explains
  everything that went wrong. Both attempts are shown. Nobody's word excuses an attempt.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Callable, Iterable, Sequence
import urllib.parse

from aws_refusals import REFUSAL_CODES

ReadJson = Callable[[str], dict]
TRUNK = 'trunk'
SAME, UNKNOWN, OTHER = 'same', 'unknown', 'other'
INPUT_CHECKS = {'Use the immutable candidate inputs': 'its inputs were refused',
                'Refuse a lock its source commit does not derive': 'its inputs were refused',
                'Refuse a dispatch while another run is active': 'another run was active'}
REFUSED_CALL_FIELDS = ('called', 'at', 'refusal')
HEX_DIGEST = re.compile(r'(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])')
HISTORY_LIMITS = (
    'If someone deletes the newest run of a workflow, nothing shows it until that workflow runs again. Any other run deleted '
    'since 30 days before the source commit of the candidate is found and is red. One deleted run therefore blocks every '
    'candidate whose source commit is up to 30 days newer than the run. Only a candidate with a later source commit clears it.',
    'A failed run that names no server counts against every candidate, unless its latest attempt began before the source '
    'commit of the candidate existed. Only a candidate with a later source commit clears it.',
    'Runs for a pull request are not read. They test the change of the pull request, not the candidate.')
_PAGE_RUNS = 100
_LISTED_RUNS = 1000     # GitHub serves no more of one listing, so a longer one continues at the oldest run read
_LISTED_GAPS = 1000


@dataclass(frozen=True)
class Attempt:
    """One attempt at a case. `fault` says which rig or AWS fault a record proves, or None."""
    run: str
    problem: str | None = None
    fault: str | None = None


@dataclass(frozen=True)
class Server:
    """The server a run tested. None stands for what nobody can determine."""
    digest: str | None = None
    source: str | None = None


@dataclass(frozen=True)
class Outcome:
    problem: str | None = None
    retry: dict | None = None


def outcome(attempts: Sequence[Attempt]) -> Outcome:
    """What all attempts at a case, oldest first, say about it together."""
    failed = [attempt for attempt in attempts if attempt.problem is not None]
    if not failed:
        return Outcome()
    first, latest = failed[0], attempts[-1]
    if len(failed) > 1:
        return Outcome(f'{len(failed)} attempts did not pass and only one can be retried: '
                       + '; '.join(f'{attempt.run}: {attempt.problem}' for attempt in failed))
    if first.fault is None:
        return Outcome(f'{first.run} did not pass and no record proves a fault of the rig or of AWS: {first.problem}')
    if first is latest:
        return Outcome(f'{first.problem} ({first.fault}; one full retry is allowed)')
    return Outcome(retry={'failedRun': first.run, 'problem': first.problem, 'fault': first.fault, 'retryRun': latest.run})


def digests_in(title: object) -> list[str]:
    """Every sha256 a run title carries, however it was typed."""
    return [f'sha256:{digest}' for digest in HEX_DIGEST.findall(str(title or '').lower())]


def compared(server: Server, tested: Server | None) -> str | None:
    """What a run says about a server: a rebuild of the same source is the same server. None when it names no server."""
    if tested is None:
        return None
    if (tested.digest and tested.digest == server.digest) or (tested.source and tested.source == server.source):
        return SAME
    return OTHER if tested.source and server.source else UNKNOWN


def counts_against(comparison: str | None) -> bool:
    """A failure counts for its own server, and for every server while its own cannot be determined."""
    return comparison in (SAME, UNKNOWN)


def every_run(workflow_url: str, read: ReadJson, since: str = '') -> tuple[list[dict], int]:
    """Every run of a workflow on every branch, and how many GitHub counts.

    With `since`, reading ends with the first page that reaches a run from before that time, and only the runs that were
    read are counted."""
    runs: dict[int, dict] = {}
    total, older = 0, ''
    while True:
        before = len(runs)
        for page in range(1, _LISTED_RUNS // _PAGE_RUNS + 1):
            answer = read(f'{workflow_url}/runs?per_page={_PAGE_RUNS}&page={page}{older}')
            runs.update((run['id'], run) for run in answer['workflow_runs'])
            total = max(total, answer['total_count'])
            if len(answer['workflow_runs']) < _PAGE_RUNS:
                return list(runs.values()), total
            if min(run['created_at'] for run in answer['workflow_runs']) < since:
                return list(runs.values()), len(runs)
        if len(runs) == before:
            return list(runs.values()), total
        older = '&created=' + urllib.parse.quote(f'<={min(run["created_at"] for run in runs.values())}')


def gaps(listed: tuple[list[dict], int], since: str, asking: int = 0) -> list[str]:
    """Why results may be missing: GitHub numbers the runs of a workflow without a gap.

    Every number missing after the last run from before `since` counts, because nobody can tell which server a deleted run
    tested. `asking` is the number of the run that asks, when it belongs to the same workflow."""
    runs, total = listed
    found = [f'GitHub counts {total} runs, but {len(runs)} were read'] if len(runs) < total else []
    numbers = {run['run_number'] for run in runs}
    before = max((run['run_number'] for run in runs if run['created_at'] < since), default=0)
    return found + missing_numbers(numbers, before, max([*numbers, asking]))


def missing_numbers(numbers: set[int], after: int, until: int) -> list[str]:
    """Which run numbers between `after` and `until` are missing. The numbers come from outside, so they are counted before they are listed."""
    between = until - after - 1
    missing = between - sum(after < number < until for number in numbers)
    if missing > _LISTED_GAPS:
        return [f'run numbers not plausible: {missing} are missing between {after} and {until}']
    listed = [str(number) for number in range(after + 1, until) if number not in numbers] if missing > 0 else []
    return [f'runs are missing on GitHub, so their results are unknown: numbers {", ".join(listed)}'] if listed else []


def jobs_of(attempt_url: str, read: ReadJson) -> list[dict]:
    """Every job of one attempt."""
    jobs: list[dict] = []
    page = 1
    while True:
        answer = read(f'{attempt_url}/jobs?per_page=100&page={page}')
        jobs += answer['jobs']
        if len(jobs) >= answer['total_count']:
            return jobs
        if not answer['jobs']:
            raise ValueError(f'{attempt_url} lists only {len(jobs)} of its jobs')
        page += 1


def _ran_a_step(job: dict) -> bool:
    return job.get('steps') != []


def _refusal(job: dict) -> str | None:
    return next((INPUT_CHECKS[step['name']] for step in job.get('steps') or []
                 if step.get('name') in INPUT_CHECKS and step.get('conclusion') == 'failure'), None)


def never_began(conclusion: str | None, jobs: Sequence[dict]) -> str | None:
    """Why a finished attempt never began its work, or None when it may have begun. Only GitHub's step record decides."""
    refusals = [reason for job in jobs if (reason := _refusal(job))]
    waited = [job for job in jobs if not _ran_a_step(job) and job.get('conclusion') in ('cancelled', 'skipped')]
    if conclusion == 'success' or len(refusals) + len(waited) < len(jobs):
        return None
    return refusals[0] if refusals else f'{conclusion} before any step ran'


def unstarted_fault(jobs: Sequence[dict]) -> str | None:
    """The jobs GitHub failed before they ran a step, when no job of the attempt ran one. A job that did run a step may
    have found a failure that only a later job would have reported."""
    failed = [str(job.get('name')) for job in jobs if job.get('conclusion') == 'failure']
    if not failed or any(_ran_a_step(job) for job in jobs):
        return None
    return 'GitHub ran no step of any job and failed ' + ', '.join(failed)


def _every_job(name: str) -> bool:
    return True


def read_attempts(run: dict, run_url: str, read: ReadJson, is_judged: Callable[[str], bool] = _every_job) -> list[dict]:
    """Every attempt of a run, oldest first. `is_judged` picks the jobs by name whose work answers the question."""
    latest = run.get('run_attempt') or 1
    return [_read_attempt(run if number == latest else read(f'{run_url}/attempts/{number}'),
                          f'{run_url}/attempts/{number}', read, is_judged) for number in range(1, latest + 1)]


def _read_attempt(attempt: dict, attempt_url: str, read: ReadJson, is_judged: Callable[[str], bool]) -> dict:
    jobs = [job for job in jobs_of(attempt_url, read) if is_judged(str(job.get('name')))]
    finished = attempt.get('status', 'completed') == 'completed'
    actor = (attempt.get('triggering_actor') or attempt.get('actor') or {}).get('login')
    return {'run': attempt['html_url'], 'actor': actor, 'conclusion': attempt.get('conclusion'),
            'neverBegan': never_began(attempt.get('conclusion'), jobs) if finished else None,
            'fault': unstarted_fault(jobs) if finished else None,
            'started': [job['name'] for job in jobs if _ran_a_step(job)],
            'unsuccessful': [job['name'] for job in jobs if job.get('conclusion') not in ('success', 'skipped')],
            'failed': [job['name'] for job in jobs if job.get('conclusion') not in ('success', 'skipped', None)]}


def clean_attempt(run: dict) -> dict:
    """The only attempt of a run that GitHub calls a success, which needs no second look at its jobs."""
    actor = (run.get('triggering_actor') or run.get('actor') or {}).get('login')
    return {'run': run['html_url'], 'actor': actor, 'conclusion': 'success', 'neverBegan': None, 'fault': None,
            'started': [], 'unsuccessful': []}


def not_counted(attempts: Iterable[dict]) -> list[dict]:
    """The attempts that never began, for a reader to check."""
    return [{'run': attempt['run'], 'actor': attempt['actor'], 'reason': attempt['neverBegan']}
            for attempt in attempts if attempt['neverBegan']]


def _is_made_of(text: object, known: Sequence[str]) -> bool:
    if not isinstance(text, str) or not text.strip('; '):
        return False
    for said in sorted(known, key=len, reverse=True):
        text = text.replace(said, '')
    return not text.strip('; ')


def refused_call_fault(failures: Sequence[object], refused_calls: object) -> str | None:
    """The AWS calls refused to the test's own role that explain every failure word for word, or None when any is left."""
    if not failures or not isinstance(refused_calls, list) or not refused_calls:
        return None
    if not all(isinstance(call, dict) and call.get('code') in REFUSAL_CODES
               and all(isinstance(call.get(name), str) and call[name].strip() for name in REFUSED_CALL_FIELDS)
               for call in refused_calls):
        return None
    known = [said for call in refused_calls for said in (call['refusal'], call.get('error')) if isinstance(said, str) and said]
    if not all(_is_made_of(failure, known) for failure in failures):
        return None
    return 'AWS refused ' + ', '.join(f'{call["called"]} with {call["code"]} at {call["at"]}' for call in refused_calls)
