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
from typing import Callable

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

import round_receipts as rounds  # noqa: E402

ROW = 'exploratory'
MINIMUM_SESSION_MINUTES = 90
ORGANIZATION = 'honua-io'
SESSION_MINUTES_RE = re.compile(r'^\s*Session minutes:\s*([0-9]+)\s*$', re.IGNORECASE | re.MULTILINE)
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
    issue = f'repos/{ORGANIZATION}/{repository}/issues/{number}'
    if not comment:
        return str(fetch(issue).get('body') or '')
    found = fetch(f'repos/{ORGANIZATION}/{repository}/issues/comments/{comment}')
    on_issue = str(found.get('issue_url') or '').lower().endswith('/' + issue.lower())
    return str(found.get('body') or '') if on_issue else None


def session_recorded(record: str, candidate_id: str, fetch: Callable[..., dict] = gh_json) -> bool:
    text = record_text(record, fetch) or ''
    minutes = [int(value) for value in SESSION_MINUTES_RE.findall(text)]
    return candidate_id in text and len(minutes) == 1 and minutes[0] >= MINIMUM_SESSION_MINUTES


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
    for name in ('--lock', '--observed', '--out'):
        parser.add_argument(name, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        label = finding_label(args.candidate_id)
        session_failures = 0 if session_recorded(args.session_record, args.candidate_id) else 1
        require_whole_organization()
        checks = exploratory_checks(session_failures, open_findings(label))
        observed = rounds.read_json(args.observed) or {}
        document = rounds.receipt(ROW, args.lock.read_bytes(), rounds.Measured(observed, checks))
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / f'{ROW}.json').write_text(json.dumps(document, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    except (OSError, ValueError) as error:
        print(f'::error::exploratory receipt: {error}', file=sys.stderr)
        return 1
    print(f"{ROW}: {document['checks']['total']} checks, {document['checks']['failed']} failed; findings label {label}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
