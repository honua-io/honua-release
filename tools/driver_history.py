#!/usr/bin/env python3
"""The verdicts of every earlier live driver run for one server, so that a new run cannot hide a failed one.

  GH_TOKEN=... python3 tools/driver_history.py earlier --platform-lock candidate-lock/platform-lock.json --run-id 42 \\
      --run-number 7 --out earlier-verdicts.json
"""
from __future__ import annotations

import argparse
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys

from attempt_rule import TRUNK, digests_in, every_run, gaps, not_counted, read_attempts
import producer_history
import rc_gate_window as window
import release_promise_v2 as promise

REPOSITORY, DRIVER = 'honua-io/honua-release', 'release-gates.yml'
VERDICT_ARTIFACT = 'release-gates-verdict'
LIVE_TITLE = 'with live AWS'
REPORTING_JOBS = ('verdict',)
SOURCE = window.ReceiptSource(REPOSITORY, DRIVER, f'{VERDICT_ARTIFACT}.json', VERDICT_ARTIFACT)


def require_alone(run_id: int, token: str) -> None:
    """Refuse this driver run while another one is active. Of two new runs the later one yields; a re-run always does."""
    listed, _ = every_run(f'{window.API}/repos/{REPOSITORY}/actions/workflows/{DRIVER}', lambda url: window._get(url, token))
    own = next((run for run in listed if run['id'] == run_id), None)
    if own is None:
        raise ValueError('GitHub does not list this run yet, so other active runs may be missing too')
    before = own['run_number'] - 1
    if before and all(run['run_number'] != before for run in listed):
        raise ValueError(f'GitHub does not list run number {before}, so nobody can tell whether it is active')
    active = [run['html_url'] for run in listed if run['id'] != run_id and run['status'] != 'completed'
              and (run['run_number'] < own['run_number'] or own['run_attempt'] > 1)]
    if active:
        raise ValueError(f'another driver run is active: {", ".join(active)}')


def _names(candidate: promise.Candidate) -> tuple:
    """What the title of a driver run carries, so that a run of the same image or source is found."""
    return candidate.id, candidate.identities['serverDigest'], candidate.server_sha


def _is_live_run_of(run: dict, candidate: promise.Candidate) -> bool:
    title = str(run.get('display_title'))
    return run.get('head_branch') == TRUNK and LIVE_TITLE in title \
        and any(name and name in title.lower() for name in _names(candidate))


def _begun_run(run: dict, attempts: list[dict], token: str) -> dict:
    """What a live run says. A re-run replaces the verdict of the first attempt, so it leaves none to read."""
    verdict = window._promise_receipt(SOURCE, run['id'], token) if len(attempts) == 1 else None
    return {'run': run['html_url'], 'verdict': verdict,
            'actor': attempts[-1]['actor'],
            'started': sorted({job for attempt in attempts for job in attempt['started']})}


def _source_committed_at(candidate: promise.Candidate, token: str) -> str | None:
    return producer_history.source_date(lambda url: window._get(url, token), candidate.server_sha) or None


def _run_started_at(run_id: int, token: str) -> str | None:
    return window._get(f'{window.API}/repos/{REPOSITORY}/actions/runs/{run_id}', token).get('run_started_at')


def earlier_runs(candidate: promise.Candidate, asking: tuple[int, int], token: str) -> dict:
    """The live `runs` of the server that began, oldest first, those `notCounted`, and the `gaps` in the history.
    `asking` is the ID and the number of the run that asks."""
    run_id, run_number = asking
    listed = every_run(f'{window.API}/repos/{REPOSITORY}/actions/workflows/{DRIVER}', lambda url: window._get(url, token))
    live = sorted((run for run in listed[0] if run['id'] != run_id and _is_live_run_of(run, candidate)),
                  key=lambda run: run['run_number'])
    found, ignored = [], []
    for run in live:
        attempts = read_attempts(run, f'{window.API}/repos/{REPOSITORY}/actions/runs/{run["id"]}',
                                 lambda url: window._get(url, token), lambda job: job not in REPORTING_JOBS)
        ignored += not_counted(attempts)
        if any(not attempt['neverBegan'] for attempt in attempts):
            found.append(_begun_run(run, attempts, token))
    return {'runs': found, 'notCounted': ignored, 'gaps': gaps(
        listed, producer_history.history_start(lambda url: window._get(url, token), candidate.server_sha), run_number)}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    earlier = commands.add_parser('earlier', help='write what the earlier live runs say')
    earlier.add_argument('--run-id', type=int, required=True, help='the driver run that asks')
    earlier.add_argument('--run-number', type=int, required=True)
    earlier.add_argument('--out', type=Path, required=True)
    named = commands.add_parser('named', help='refuse a run title that later runs could not find')
    named.add_argument('--title', required=True)
    alone = commands.add_parser('alone', help='refuse this run while another one is active')
    alone.add_argument('--run-id', type=int, required=True)
    for command in (earlier, named):
        command.add_argument('--platform-lock', type=Path, required=True)
    return parser


def _require_named(candidate: promise.Candidate, title: str) -> None:
    missing = [name for name in _names(candidate) if not name or name not in title]
    if missing or not re.search('with(out)? live AWS', title):
        raise ValueError(f'the run is named {title!r}, without {", ".join(map(str, missing)) or LIVE_TITLE}')


def _candidate(arguments: argparse.Namespace) -> promise.Candidate:
    return promise.Candidate.from_lock(arguments.platform_lock.read_bytes())


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    problem, found = None, {'runs': [], 'notCounted': [], 'gaps': []}
    try:
        if arguments.command == 'alone':
            require_alone(arguments.run_id, os.environ['GH_TOKEN'])
        elif arguments.command == 'named':
            _require_named(_candidate(arguments), arguments.title)
        else:
            candidate, token = _candidate(arguments), os.environ['GH_TOKEN']
            found = earlier_runs(candidate, (arguments.run_id, arguments.run_number), token) | {
                'sourceCommittedAt': _source_committed_at(candidate, token),
                'runStartedAt': _run_started_at(arguments.run_id, token)}
    except (OSError, ValueError, KeyError, TypeError, HTTPException) as error:
        problem = f"{type(error).__name__}: {error} {getattr(error, 'url', '')}".strip()
        found['gaps'].append(f'the history could not be read: {problem}')
        print(f'driver history: {problem}', file=sys.stderr)
    if arguments.command == 'earlier':
        arguments.out.write_text(json.dumps(found, indent=2) + '\n', encoding='utf-8')
    return 1 if problem else 0


if __name__ == '__main__':
    sys.exit(main())
