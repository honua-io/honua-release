#!/usr/bin/env python3
"""Candidate-bound evaluation receipt collection and verification for GA AI capabilities."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import NamedTuple

import rc_gate_window as gate
import release_promise
import skill_evals
from execution_order import instant

WINDOW_DAYS = 7


class ReceiptSource(NamedTuple):
    """Where candidate evaluation receipts are read from."""
    root: Path
    receipts_dir: Path | None
    token: str


def declared_refs(ledger: dict) -> set[str]:
    return {ref for refs in ledger['evaluations'].values() for ref in refs}


def outcome_passed(outcome, now: dt.datetime) -> bool:
    if not isinstance(outcome, dict) or outcome.get('status') != 'PASS':
        return False
    observed = instant(outcome.get('observedAt'))
    return observed is not None and now - dt.timedelta(days=WINDOW_DAYS) <= observed <= now


def outcome_status(outcome, now: dt.datetime) -> str:
    if not isinstance(outcome, dict):
        return 'missing'
    status = outcome.get('status')
    if status == 'PASS':
        if outcome_passed(outcome, now):
            return 'PASS'
        observed = instant(outcome.get('observedAt'))
        if observed is not None and observed < now - dt.timedelta(days=WINDOW_DAYS):
            return 'expired'
        return 'invalid'
    return status if isinstance(status, str) and status else 'invalid'


def _local_run(row: dict, doc: dict) -> dict:
    if row.get('source') == 'manifest-input':
        return {'source': 'manifest-input', 'actor': '', 'reports': [doc]}
    observed = doc.get('observedAt')
    return {
        'id': 1, 'status': 'completed', 'conclusion': 'success',
        'head_branch': 'trunk', 'event': 'workflow_dispatch',
        'path': f".github/workflows/{row['workflow']}",
        'run_started_at': observed, 'updated_at': observed, 'reports': [doc],
    }


def _load_local_records(receipts_dir: Path, rows: list[dict]) -> tuple[dict, set[str]]:
    if not receipts_dir.is_dir():
        raise ValueError(f'evaluation receipts directory not found: {receipts_dir}')
    records, unreadable = {}, set()
    for row in rows:
        path = receipts_dir / row['receipt']
        if not path.is_file():
            records[row['id']] = []
            continue
        try:
            doc = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            unreadable.add(row['id'])
            continue
        if not isinstance(doc, dict):
            unreadable.add(row['id'])
            continue
        records[row['id']] = [_local_run(row, doc)]
    return records, unreadable


def _reported_fail(runs: list[dict]) -> bool:
    docs = [doc for run in runs for doc in run.get('reports', []) if isinstance(doc, dict)]
    return any(doc.get('status') == 'FAIL' for doc in docs)


def _promise_outcomes(row_ids: set[str], candidate, context: tuple) -> dict[str, dict]:
    now, source, contract_path = context
    if not row_ids:
        return {}
    contract_by_id = {row['id']: row for row in release_promise.load_contract(contract_path)}
    needed = [contract_by_id[row_id] for row_id in sorted(row_ids) if row_id in contract_by_id]
    if not needed:
        return {}
    if source.receipts_dir is not None:
        records, unreadable = _load_local_records(source.receipts_dir, needed)
    elif source.token:
        records, unreadable = release_promise.collect(needed, source.token, now), set()
    else:
        return {f"promise:{row['id']}": {'status': 'missing', 'observedAt': None} for row in needed}
    outcomes = {}
    for row in needed:
        ref = f"promise:{row['id']}"
        if row['id'] in unreadable:
            outcomes[ref] = {'status': 'invalid', 'observedAt': None}
            continue
        runs = records.get(row['id'], [])
        verdict = release_promise.evaluate_row(row, runs, (candidate, now))
        status = 'FAIL' if verdict['status'] == 'invalid' and _reported_fail(runs) else verdict['status']
        observed = verdict.get('observedAt')
        if observed and verdict.get('sourceObservedAt'):
            observed = min((observed, verdict['sourceObservedAt']), key=instant)
        outcomes[ref] = {'status': status, 'observedAt': observed}
    return outcomes


def _path_outcome(target: str, candidate, context: tuple) -> dict:
    now, root = context
    if not skill_evals.repo_file(root, target):
        return {'status': 'missing', 'observedAt': None}
    try:
        doc = json.loads((root / target).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'status': 'invalid', 'observedAt': None}
    if not isinstance(doc, dict) or doc.get('schema') != 'honua.release-promise-receipt/v1':
        return {'status': 'invalid', 'observedAt': None}
    if doc.get('status') != 'PASS':
        return {'status': 'FAIL' if doc.get('status') == 'FAIL' else 'invalid', 'observedAt': None}
    observed = instant(doc.get('observedAt'))
    oldest = now - dt.timedelta(days=WINDOW_DAYS)
    valid = (doc.get('certifying') is not False and not gate.is_diagnostic(doc)
             and gate.matches_candidate(doc, candidate) and observed is not None
             and oldest <= observed <= now)
    if not valid:
        return {'status': 'invalid', 'observedAt': None}
    stamp = doc['observedAt']
    if 'sourceObservedAt' in doc:
        source = instant(doc.get('sourceObservedAt'))
        if source is None or not oldest <= source <= observed:
            return {'status': 'invalid', 'observedAt': None}
        stamp = min((stamp, doc['sourceObservedAt']), key=instant)
    return {'status': 'PASS', 'observedAt': stamp}


def collect_outcomes(ledger: dict, candidate, context: tuple) -> dict[str, dict]:
    """Collect candidate-bound outcomes for every evaluation reference in `ledger`."""
    now, source, contract_path = context
    if source.receipts_dir is not None and not source.receipts_dir.is_dir():
        raise ValueError(f'evaluation receipts directory not found: {source.receipts_dir}')
    if candidate is None:
        return {}
    refs = declared_refs(ledger)
    promise_ids = {ref.partition(':')[2] for ref in refs if ref.startswith('promise:')}
    path_targets = sorted(ref.partition(':')[2] for ref in refs if ref.startswith('path:'))
    outcomes = _promise_outcomes(promise_ids, candidate, (now, source, contract_path))
    for target in path_targets:
        outcomes[f'path:{target}'] = _path_outcome(target, candidate, (now, source.root))
    return outcomes
