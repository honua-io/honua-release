"""The one writer of release promise v2 receipts."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import NamedTuple

import release_promise_v2 as promise


class Measured(NamedTuple):
    """One row's observed identities and its (total, failed) checks."""
    observed: dict
    checks: tuple[int, int]


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def observed_names(row: str) -> list[str]:
    return next(item['observes'] for item in promise.load_contract()['rows'] if item['id'] == row)


def receipt(row: str, lock_bytes: bytes, measured: Measured) -> dict:
    observed, (total, failed) = measured
    return {'schema': promise.RECEIPT_SCHEMA, 'row': row, 'candidateId': promise.candidate_id(lock_bytes),
            'executed': True, 'checks': {'total': total, 'failed': failed},
            'status': 'pass' if total > 0 and failed == 0 else 'fail', 'observedAt': utc_now(),
            'observed': {name: observed[name] for name in observed_names(row) if name in observed}}


def identity_failures(row: str, lock_bytes: bytes, observed: dict) -> list[str]:
    """Observed identities missing from `observed`, unbound in the lock, or differing from it."""
    identities = promise.Candidate.from_lock(lock_bytes).identities
    return [name for name in observed_names(row)
            if identities.get(name) is None or observed.get(name) != identities.get(name)]


def verified_receipt(row: str, lock_bytes: bytes, measured: Measured) -> dict:
    """Build a row receipt, counting each missing, unbound, or mismatched identity as failed."""
    observed, (total, failed) = measured
    missing = identity_failures(row, lock_bytes, observed)
    return receipt(row, lock_bytes, Measured(observed, (total + len(missing), failed + len(missing))))


def write_json(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def write_receipt(directory: Path, document: dict) -> None:
    """Write the receipt under the file name the contract gives its row."""
    write_json(directory / f"{document['row']}.json", document)
    print(f"{document['row']}: {document['checks']['total']} checks, {document['checks']['failed']} failed")
