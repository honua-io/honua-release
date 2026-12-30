#!/usr/bin/env python3
"""List what deleted gate stacks kept in the gate account, or delete items of a list that a person approved.

`list` only reads. `delete` needs the approved list file and its SHA-256, takes one resource type per run, and checks
every rule again for each item. Both write names only to --out-dir; what they print is counts and the list's digest.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
import datetime as dt
import json
import os
from pathlib import Path
import sys
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from gate_leftovers.account import READ_ERRORS, Account, describe_error
from gate_leftovers.deletion import FAILED, REFUSED, Order, Outcome, Remover
from gate_leftovers.kinds import KINDS
from gate_leftovers.listing import list_leftovers, protected_stack_states
from gate_leftovers.records import ListRefused, Scope, digest, list_bytes, read_approved
from gate_leftovers.rules import Protected
from launch_stack_aws import AwsJsonTransport

DEFAULT_REGION = 'us-east-1'
PROTECTED_VARIABLE = 'HONUA_GATE_LEFTOVER_PROTECTED'
DEFAULT_LIMIT = 5


def _publish(lines: list[str]) -> None:
    text = '\n'.join(lines) + '\n'
    print(text, end='')
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary_path:
        with open(summary_path, 'a', encoding='utf-8') as stream:
            stream.write(text)


def _write(path: Path, document: dict) -> None:
    """Replace the file in one step: a run that is cut off leaves the last complete version."""
    partial = path.with_suffix('.partial')
    partial.write_text(json.dumps(document, indent=2) + '\n', encoding='utf-8')
    partial.replace(path)


def _count_lines(title: str, counts: Counter) -> list[str]:
    return ['', f'### {title}', ''] + [f'- {name}: {count}' for name, count in sorted(counts.items())]


def run_list(aws: Any, args: argparse.Namespace, protected: Protected) -> int:
    account = Account(aws)
    states = protected_stack_states(account, protected)
    listing = list_leftovers(account, protected)
    content = list_bytes(args.scope, dt.datetime.now(dt.timezone.utc).isoformat(), listing.candidates)
    (args.out_dir / 'candidates.json').write_bytes(content)
    _write(args.out_dir / 'kept.json', {'protected_stacks': states, 'kept': [asdict(item) for item in listing.kept]})
    _publish(['## Gate leftovers: list only, nothing was changed', '', f'List SHA-256: `{digest(content)}`',
              *_count_lines('May be deleted once approved', Counter(item.resource_type for item in listing.candidates)),
              *_count_lines('Kept', Counter(f'{item.resource_type}, {item.reason}' for item in listing.kept))])
    if listing.unreadable:
        print(f'::error::{listing.unreadable} reads failed; what they concern is kept and the list is incomplete')
    if listing.to_remove:
        print(f'::error::{listing.to_remove} registrations with Systems Manager are left; an operator has to remove them')
    return 1 if listing.unreadable or listing.to_remove else 0


def run_delete(aws: Any, args: argparse.Namespace, protected: Protected) -> int:
    approved = read_approved(args.approved_list, args.approved_sha256, args.scope)
    before = protected_stack_states(Account(aws), protected)

    def record(outcomes: list[Outcome]) -> None:
        _write(args.out_dir / 'outcomes.json', {
            'approved_sha256': args.approved_sha256, 'outcomes': [asdict(outcome) for outcome in outcomes]})

    outcomes = Remover(aws, protected, record).run(approved, Order(args.resource_type, args.limit))
    counts = Counter(outcome.result for outcome in outcomes)
    _publish([f'## Gate leftovers: delete {args.resource_type}', '', f'Approved list SHA-256: `{args.approved_sha256}`',
              *_count_lines('Outcome', counts)])
    _write(args.out_dir / 'protected.json', {
        'before': before, 'after': protected_stack_states(Account(aws), protected)})
    return 1 if counts[FAILED] or counts[REFUSED] else 0


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.set_defaults(run=run_list)
    parser.add_argument('--region', default=DEFAULT_REGION)
    parser.add_argument('--out-dir', type=Path, required=True, help='private: the files written here name resources')
    modes = parser.add_subparsers(dest='mode')
    modes.add_parser('list', help='the default: read only')
    delete = modes.add_parser('delete', help='delete approved items of one type')
    delete.set_defaults(run=run_delete)
    delete.add_argument('--approved-list', type=Path, required=True)
    delete.add_argument('--approved-sha256', required=True)
    delete.add_argument('--resource-type', choices=list(KINDS), required=True)
    delete.add_argument('--limit', type=_positive, default=DEFAULT_LIMIT)
    return parser


def main(argv: list[str] | None = None, aws: Any = None) -> int:
    args = _parser().parse_args(argv)
    aws = aws or AwsJsonTransport(args.region)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    try:
        protected = Protected.parse(os.environ.get(PROTECTED_VARIABLE, ''))
        args.scope = Scope(aws('sts', 'get-caller-identity')['Account'], args.region)
        return args.run(aws, args, protected)
    except ListRefused as error:
        print(f'::error::Refused: {error}')
    except READ_ERRORS as error:
        print(f'::error::Stopped: {describe_error(error)}')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
