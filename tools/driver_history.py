#!/usr/bin/env python3
"""The verdicts of every earlier live driver run for one server image, so that a new run cannot hide a failed one.

  GH_TOKEN=... python3 tools/driver_history.py --platform-lock candidate-lock/platform-lock.json --run-id 42 \\
      --out earlier-verdicts.json
"""
from __future__ import annotations

import argparse
import datetime as dt
from http.client import HTTPException
import json
import os
from pathlib import Path
import sys

import rc_gate_window as window
import release_promise_v2 as promise
import run_history

REPOSITORY, DRIVER = 'honua-io/honua-release', 'release-gates.yml'
VERDICT_ARTIFACT = 'release-gates-verdict'
LIVE_TITLE = 'with live AWS'
REPORTING_JOBS = ('verdict',)
SOURCE = window.ReceiptSource(REPOSITORY, DRIVER, f'{VERDICT_ARTIFACT}.json', VERDICT_ARTIFACT)
BEGINNING = dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def _verdict(run: dict, token: str) -> dict | None:
    """The run's verdict, or None. A re-run replaces the verdict of its first attempt, so neither can be read."""
    return window._promise_receipt(SOURCE, run['id'], token) if run.get('run_attempt') == 1 else None


def _never_began(run: dict, token: str) -> dict | None:
    run_url = f'{window.API}/repos/{REPOSITORY}/actions/runs/{run["id"]}'
    return run_history.never_began(run, run_history.run_jobs(run_url, lambda url: window._get(url, token)), REPORTING_JOBS)


def _is_live_run_of(run: dict, candidate: promise.Candidate) -> bool:
    title = str(run.get('display_title'))
    return LIVE_TITLE in title and (candidate.id in title or candidate.identities['serverDigest'] in title)


def earlier_runs(candidate: promise.Candidate, own_run_id: int, token: str) -> dict:
    """`verdicts` of the live runs that began, oldest first, and the runs that `neverBegan`."""
    listing = f'{window.API}/repos/{REPOSITORY}/actions/workflows/{DRIVER}/runs?branch=trunk'
    runs, complete = window._completed_history(listing, token, BEGINNING)
    if not complete:
        raise ValueError('the earlier runs of the driver could not be listed in full')
    live = sorted((run for run in runs if run['id'] != own_run_id and _is_live_run_of(run, candidate)),
                  key=lambda run: run['created_at'])
    idle = {run['id']: reason for run in live if (reason := _never_began(run, token))}
    return {'verdicts': [{'run': run['html_url'], 'verdict': _verdict(run, token)} for run in live if run['id'] not in idle],
            'neverBegan': list(idle.values())}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--platform-lock', type=Path, required=True)
    parser.add_argument('--run-id', type=int, required=True, help='the driver run that asks')
    parser.add_argument('--out', type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        candidate = promise.Candidate.from_lock(arguments.platform_lock.read_bytes())
        found = earlier_runs(candidate, arguments.run_id, os.environ['GH_TOKEN'])
    except (OSError, ValueError, KeyError, TypeError, HTTPException) as error:
        print(f'driver history: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    arguments.out.write_text(json.dumps(found, indent=2) + '\n', encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
