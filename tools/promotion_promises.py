#!/usr/bin/env python3
"""Enforce release promise v2 on the candidate a promotion publishes.

Producer receipts name the qualification lock, because they run before the minting train adds its
post-gate references to the published lock. Both locks are retained in the certified bundle. They must
bind the same identities and honua-server commit, and the qualification lock is then evaluated by
tools/rc_gate_window.py. The security-open-high receipt is the one a security-summary actor supplied to the
gate-release-promise run for that candidate that executed last; it is evaluated again here, not trusted as a verdict.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import urllib.error
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import evidence_age  # noqa: E402
import rc_gate_window as window  # noqa: E402
from execution_order import AmbiguousOrder, instant, latest_execution  # noqa: E402
import release_promise_v2 as promise  # noqa: E402

REPO = 'honua-io/honua-release'
REPORT = window.ReceiptSource(REPO, window.PROMISE_GATE, 'release-promise-report.json', 'release-promise-report')


def qualified_candidate(train_root: Path) -> promise.Candidate:
    """The candidate the producers tested, refused unless the published lock binds the same one."""
    qualified, published = (promise.Candidate.from_lock((train_root / name).read_bytes())
                            for name in ('qualification-lock.json', 'platform-lock.json'))
    if not qualified.server_sha or qualified.server_sha != published.server_sha:
        raise ValueError('the published lock names another honua-server commit than the qualification lock')
    differing = [name for name in promise.IDENTITIES if qualified.identities[name] != published.identities[name]]
    if differing:
        raise ValueError(f"the published lock and the qualification lock differ in {', '.join(differing)}")
    return qualified


def _security_summary_run(run: dict, candidate_id: str) -> bool:
    """A trunk gate run for this candidate that a trusted operator both dispatched and, if re-run, re-ran."""
    dispatcher = (run.get('actor') or {}).get('login')
    return (run.get('event') == 'workflow_dispatch' and candidate_id in str(run.get('display_title'))
            and {dispatcher, window.trusted_promise_actor(run)} <= promise.SECURITY_SUMMARY_ACTORS)


def attested_security_summary(candidate_id: str, token: str, since: dt.datetime) -> tuple[str, dict] | None:
    """The actor and receipt of the evaluation of this candidate that executed last, or None.

    A re-run keeps its dispatch time, so the history reaches back to the re-run horizon and order is read from
    execution. Only runs a security-summary actor dispatched count, and an unknown order yields None."""
    listing = (f'{window.API}/repos/{REPO}/actions/workflows/{window.PROMISE_GATE}/runs?'
               + urllib.parse.urlencode({'branch': 'trunk', 'status': 'completed'}))
    history, complete = window._completed_history(listing, token, since - window.RERUN_HORIZON)
    runs = [run for run in history if _security_summary_run(run, candidate_id)
            and (instant(run.get('updated_at')) or since) >= since]
    if not complete or not runs:
        return None
    try:
        newest = latest_execution(runs)
    except AmbiguousOrder:
        return None
    report = window._promise_receipt(REPORT, newest['id'], token) or {}
    receipts = [row.get('receipt') for row in report.get('rows') or [] if row.get('id') == promise.SECURITY_SUMMARY_ROW]
    if report.get('candidateId') != candidate_id or len(receipts) != 1 or not isinstance(receipts[0], dict):
        return None
    return newest['actor']['login'], receipts[0]


def enforce(train_root: Path, outputs: list[str], token: str) -> int:
    """Exit code of the enforced evaluation of the qualification lock."""
    candidate = qualified_candidate(train_root)
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=evidence_age.longest_days(promise.load_contract()))
    argv = ['--platform-lock-file', str(train_root / 'qualification-lock.json'), *outputs, '--enforce']
    attested = attested_security_summary(candidate.id, token, since)
    with tempfile.TemporaryDirectory() as scratch:
        if attested:
            actor, receipt = attested
            summary = Path(scratch) / 'security-open-high.json'
            summary.write_text(json.dumps(receipt), encoding='utf-8')
            argv += ['--security-summary', str(summary), '--security-summary-actor', actor]
        return window.main(argv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--train-root', type=Path, required=True, help='retained certified-candidate bundle of the minting run')
    parser.add_argument('--out', required=True)
    parser.add_argument('--markdown', required=True)
    parser.add_argument('--github-output', type=Path)
    args = parser.parse_args(argv)
    token = os.environ.get('GH_TOKEN')
    if not token:
        parser.error('GH_TOKEN with producer Actions read access is required')
    try:
        code = enforce(args.train_root, ['--out', args.out, '--markdown', args.markdown], token)
        candidate = qualified_candidate(args.train_root)
    except (OSError, ValueError, urllib.error.URLError) as error:
        print(f'::error::release promises: {error}', file=sys.stderr)
        return 2
    if code == 0 and args.github_output:
        with args.github_output.open('a', encoding='utf-8') as stream:
            stream.write(f"candidate_id={candidate.id}\nserver_sha={candidate.server_sha}\n"
                         f"server_digest={candidate.identities['serverDigest']}\n")
    return code


if __name__ == '__main__':
    raise SystemExit(main())
