#!/usr/bin/env python3
"""The exploratory row's receipt: one recorded session of at least 90 minutes, and no open P0 or P1 found in it.

Findings are issues labelled `found-in/<candidate>` (the first 12 hexadecimal characters of the
candidate ID: label names are limited to 50 characters) and `priority/P0` or `priority/P1`, in any
honua-io repository. Each open one is a failed check. Only counts are written: no issue titles,
numbers or repository names, because some trackers are private.

The session record is a honua-io issue, or a comment on one, whose text names the full candidate ID.
A search GitHub reports as incomplete is an error, never a count of zero.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

import round_receipts as rounds  # noqa: E402

ROW = 'exploratory'
MINIMUM_SESSION_MINUTES = 90
BLOCKING_PRIORITIES = ('priority/P0', 'priority/P1')
RECORD_RE = re.compile(r'^https://github\.com/honua-io/([A-Za-z0-9._-]+)/issues/([0-9]+)(?:#issuecomment-([0-9]+))?$')
CANDIDATE_RE = re.compile(r'^sha256:([0-9a-f]{64})$')


def finding_label(candidate_id: str) -> str:
    match = CANDIDATE_RE.fullmatch(candidate_id)
    if not match:
        raise ValueError('the candidate ID must be sha256:<64 hexadecimal characters>')
    return f'found-in/{match.group(1)[:12]}'


def gh_json(*arguments: str) -> dict:
    result = subprocess.run(['gh', 'api', '-X', 'GET', *arguments], capture_output=True, text=True, timeout=60,
                            check=False, stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise ValueError(f'gh api {arguments[0]} failed')
    return json.loads(result.stdout)


def record_text(record: str, fetch: Callable[..., dict] = gh_json) -> str | None:
    match = RECORD_RE.fullmatch(record)
    if not match:
        return None
    repository, number, comment = match.groups()
    path = (f'repos/honua-io/{repository}/issues/comments/{comment}' if comment
            else f'repos/honua-io/{repository}/issues/{number}')
    return str(fetch(path).get('body') or '')


def session_recorded(session: tuple[str, int], candidate_id: str, fetch: Callable[..., dict] = gh_json) -> bool:
    record, minutes = session
    text = record_text(record, fetch) if minutes >= MINIMUM_SESSION_MINUTES else None
    return text is not None and candidate_id in text


def search_open_findings(label: str, priority: str, fetch: Callable[..., dict] = gh_json) -> int:
    query = f'org:honua-io is:issue is:open label:"{label}" label:"{priority}"'
    result = fetch('search/issues', '-f', f'q={query}')
    if result.get('incomplete_results') is not False or type(result.get('total_count')) is not int:
        raise ValueError(f'the issue search for {priority} was incomplete')
    return result['total_count']


def exploratory_checks(session_held: bool, label: str,
                       count_open: Callable[[str, str], int] = search_open_findings) -> tuple[int, int]:
    open_findings = sum(count_open(label, priority) for priority in BLOCKING_PRIORITIES)
    return 1 + max(1, open_findings), (0 if session_held else 1) + open_findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--candidate-id', required=True)
    parser.add_argument('--session-record', required=True, help='the issue or discussion that records the session')
    parser.add_argument('--session-minutes', type=int, required=True)
    for name in ('--lock', '--observed', '--out'):
        parser.add_argument(name, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        label = finding_label(args.candidate_id)
        held = session_recorded((args.session_record, args.session_minutes), args.candidate_id)
        checks = exploratory_checks(held, label)
        observed = rounds.read_json(args.observed) or {}
        document = rounds.receipt(ROW, args.lock.read_bytes(), observed, checks)
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / f'{ROW}.json').write_text(json.dumps(document, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    except (OSError, ValueError) as error:
        print(f'::error::exploratory receipt: {error}', file=sys.stderr)
        return 1
    print(f"{ROW}: {document['checks']['total']} checks, {document['checks']['failed']} failed; findings label {label}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
