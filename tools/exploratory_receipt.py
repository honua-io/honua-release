#!/usr/bin/env python3
"""The exploratory row's receipt: one recorded session of at least 90 minutes, and no open P0 or P1 found in it.

Findings are issues labelled `found-in/<candidate>` (the first 12 hexadecimal characters of the
candidate ID: label names are limited to 50 characters) and `priority/P0` or `priority/P1`, in any
honua-io repository. Each open one is a failed check. Only counts are written: no issue titles,
numbers or repository names, because some trackers are private.

The session record is a honua-io issue, or a comment on that issue, whose text names the full candidate
ID and states `Session minutes: <n>`. The search counts only when the token sees every repository in
the organization and GitHub reports the search complete; otherwise it is an error, never zero.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable, NamedTuple

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TOOLS_DIR.parent / 'certification'))

from execution_order import instant  # noqa: E402
from promise_receipt import Measured, verified_receipt, write_receipt  # noqa: E402
from round_receipts import read_json  # noqa: E402

ROW = 'exploratory'
MINIMUM_SESSION_MINUTES = 90
ORGANIZATION = 'honua-io'
SESSION_MINUTES_RE = re.compile(r'^\s*Session minutes:\s*([0-9]+)\s*$', re.IGNORECASE | re.MULTILINE)
BLOCKING_PRIORITIES = ('priority/P0', 'priority/P1')
RECORD_RE = re.compile(r'^https://github\.com/honua-io/([A-Za-z0-9._-]+)/issues/([0-9]+)(?:#issuecomment-([0-9]+))?$')
CANDIDATE_RE = re.compile(r'^sha256:([0-9a-f]{64})$')


class SessionExpectation(NamedTuple):
    """What a valid exploratory session record must name and postdate."""
    candidate_id: str
    not_before: str | None = None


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


def fetch_session_record(record: str, fetch: Callable[..., dict] = gh_json) -> dict | None:
    match = RECORD_RE.fullmatch(record)
    if not match:
        return None
    repository, number, comment = match.groups()
    issue = f'repos/{ORGANIZATION}/{repository}/issues/{number}'
    if not comment:
        found = fetch(issue)
        return None if not isinstance(found, dict) or 'pull_request' in found else found
    found = fetch(f'repos/{ORGANIZATION}/{repository}/issues/comments/{comment}')
    on_issue = isinstance(found, dict) and str(found.get('issue_url') or '').lower().endswith('/' + issue.lower())
    return found if on_issue else None


def record_text(record: str, fetch: Callable[..., dict] = gh_json) -> str | None:
    found = fetch_session_record(record, fetch)
    return str(found.get('body') or '') if found is not None else None


def _names_candidate(text: str, candidate_id: str) -> bool:
    return bool(re.search(rf'(?<![0-9a-f]){re.escape(candidate_id)}(?![0-9a-f])', text))


def _record_fresh(found: dict, not_before: str | None) -> bool:
    if not not_before:
        return True
    floor, created = instant(not_before), instant(found.get('created_at'))
    return floor is not None and created is not None and created >= floor


def session_recorded(record: str, expected: str | SessionExpectation, fetch: Callable[..., dict] = gh_json) -> bool:
    goal = expected if isinstance(expected, SessionExpectation) else SessionExpectation(expected)
    found = fetch_session_record(record, fetch)
    if found is None or not _record_fresh(found, goal.not_before):
        return False
    text = str(found.get('body') or '')
    minutes = [int(value) for value in SESSION_MINUTES_RE.findall(text)]
    return _names_candidate(text, goal.candidate_id) and len(minutes) == 1 and minutes[0] >= MINIMUM_SESSION_MINUTES


def count_visible_repositories() -> int:
    result = subprocess.run(['gh', 'api', '--paginate', f'orgs/{ORGANIZATION}/repos?type=all&per_page=100',
                             '--jq', 'length'], capture_output=True, text=True, timeout=120, check=False,
                            stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise ValueError('listing the organization repositories failed')
    return sum(int(line) for line in result.stdout.split())


def require_whole_organization(fetch: Callable[..., dict] = gh_json,
                               visible: Callable[[], int] = count_visible_repositories) -> None:
    organization = fetch(f'orgs/{ORGANIZATION}')
    public, private = organization.get('public_repos'), organization.get('total_private_repos')
    if type(public) is not int or type(private) is not int or visible() != public + private:
        raise ValueError('the search token does not see every organization repository')


def search_open_findings(label: str, priority: str, fetch: Callable[..., dict] = gh_json) -> int:
    query = f'org:honua-io is:issue is:open label:"{label}" label:"{priority}"'
    result = fetch('search/issues', '-f', f'q={query}')
    if result.get('incomplete_results') is not False or type(result.get('total_count')) is not int:
        raise ValueError(f'the issue search for {priority} was incomplete')
    return result['total_count']


def open_findings(label: str, count_open: Callable[[str, str], int] = search_open_findings) -> int:
    return sum(count_open(label, priority) for priority in BLOCKING_PRIORITIES)


def exploratory_checks(session_failures: int, findings: int) -> tuple[int, int]:
    """One session check, and one failed check per open finding (one passed check when there are none)."""
    return 1 + max(1, findings), session_failures + findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--candidate-id', required=True)
    parser.add_argument('--session-record', required=True, help='the issue, or issue comment, that records the session')
    parser.add_argument('--not-before', help='UTC ISO timestamp the session record must not predate')
    for name in ('--lock', '--observed', '--out'):
        parser.add_argument(name, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        label = finding_label(args.candidate_id)
        if args.not_before and instant(args.not_before) is None:
            raise ValueError('--not-before must be a UTC ISO timestamp')
        goal = SessionExpectation(args.candidate_id, args.not_before)
        session_failures = 0 if session_recorded(args.session_record, goal) else 1
        require_whole_organization()
        checks = exploratory_checks(session_failures, open_findings(label))
        observed = read_json(args.observed)
        if observed is None:
            raise ValueError(f'{args.observed} is missing or not a JSON object')
        document = verified_receipt(ROW, args.lock.read_bytes(), Measured(observed, checks))
        write_receipt(args.out, document)
    except (OSError, ValueError) as error:
        print(f'::error::exploratory receipt: {error}', file=sys.stderr)
        return 1
    print(f'findings label {label}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
