"""What the runs of a release gate say together about one server image, whichever gate asks.

- Every attempt counts. A run missing from GitHub's numbering is a gap, and a gap is red.
- An attempt that never began its work is no attempt. It is listed with who started it and why it did not begin.
- A failure follows the server image to every later candidate that carries it.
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
UNKNOWN_IMAGE = 'unknown'
INPUT_CHECKS = frozenset({'Use the immutable candidate inputs', 'Refuse a lock its source commit does not derive'})
REFUSED_CALL_FIELDS = ('called', 'at', 'refusal')
HEX_DIGEST = re.compile(r'(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])')
_PAGE_RUNS = 100
_LISTED_RUNS = 1000     # GitHub serves no more of one listing, so a longer one continues at the oldest run read


@dataclass(frozen=True)
class Attempt:
    """One attempt at a case. `fault` says which rig or AWS fault a record proves, or None."""
    run: str
    problem: str | None = None
    fault: str | None = None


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


def counts_against(image: str | None, image_of_run: str | None) -> bool:
    """A failure counts for its own image, and for every image while its own cannot be determined."""
    return image_of_run is not None and image_of_run in (image, UNKNOWN_IMAGE)


def every_run(workflow_url: str, read: ReadJson) -> tuple[list[dict], int]:
    """Every run of a workflow on every branch, and how many GitHub counts."""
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
        if len(runs) == before:
            return list(runs.values()), total
        older = '&created=' + urllib.parse.quote(f'<={min(run["created_at"] for run in runs.values())}')


def gaps(listed: tuple[list[dict], int], own: Iterable[int], asking: int = 0) -> list[str]:
    """Why results of the image may be missing: GitHub numbers the runs of a workflow without a gap.

    `own` numbers the runs of the image. Runs older than the first of them say nothing about it. `asking` is the number
    of the run that asks, when it belongs to the same workflow."""
    runs, total = listed
    found = [f'GitHub counts {total} runs, but {len(runs)} were read'] if len(runs) < total else []
    numbers = {run['run_number'] for run in runs}
    if first := min(own, default=0):
        before = max((number for number in numbers if number < first), default=0)
        missing = [number for number in range(before + 1, max([*numbers, asking])) if number not in numbers]
        found += [f'runs are missing on GitHub, so their results are unknown: numbers {", ".join(map(str, missing))}'] \
            if missing else []
    return found


def _jobs(attempt_url: str, read: ReadJson) -> list[dict]:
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


def _refused_its_inputs(job: dict) -> bool:
    return any(step.get('name') in INPUT_CHECKS and step.get('conclusion') == 'failure' for step in job.get('steps') or [])


def never_began(conclusion: str | None, jobs: Sequence[dict]) -> str | None:
    """Why a finished attempt never began its work, or None when it may have begun. Only GitHub's step record decides."""
    refused = [job for job in jobs if _refused_its_inputs(job)]
    waited = [job for job in jobs if not _ran_a_step(job) and job.get('conclusion') in ('cancelled', 'skipped')]
    if conclusion == 'success' or len(refused) + len(waited) < len(jobs):
        return None
    return 'its inputs were refused' if refused else f'{conclusion} before any step ran'


def unstarted_fault(jobs: Sequence[dict]) -> str | None:
    """The jobs GitHub failed before they ran a step, when no job of the attempt ran one. A job that did run a step may
    have found a failure that only a later job would have reported."""
    failed = [str(job.get('name')) for job in jobs if job.get('conclusion') == 'failure']
    if not failed or any(_ran_a_step(job) for job in jobs):
        return None
    return 'GitHub ran no step of any job and failed ' + ', '.join(failed)


def read_attempts(run: dict, run_url: str, read: ReadJson, reporting: Iterable[str] = ()) -> list[dict]:
    """Every attempt of a run, oldest first. `reporting` names the jobs that run whatever happened to the others."""
    latest = run.get('run_attempt') or 1
    return [_read_attempt(run if number == latest else read(f'{run_url}/attempts/{number}'),
                          f'{run_url}/attempts/{number}', read, frozenset(reporting)) for number in range(1, latest + 1)]


def _read_attempt(attempt: dict, attempt_url: str, read: ReadJson, reporting: frozenset) -> dict:
    jobs = [job for job in _jobs(attempt_url, read) if job.get('name') not in reporting]
    finished = attempt.get('status', 'completed') == 'completed'
    actor = (attempt.get('triggering_actor') or attempt.get('actor') or {}).get('login')
    return {'run': attempt['html_url'], 'actor': actor, 'conclusion': attempt.get('conclusion'),
            'neverBegan': never_began(attempt.get('conclusion'), jobs) if finished else None,
            'fault': unstarted_fault(jobs) if finished else None,
            'started': [job['name'] for job in jobs if _ran_a_step(job)],
            'unsuccessful': [job['name'] for job in jobs if _ran_a_step(job)
                             and job.get('conclusion') not in ('success', 'skipped')]}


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
