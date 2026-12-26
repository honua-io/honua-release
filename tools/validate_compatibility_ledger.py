#!/usr/bin/env python3
"""Validate compatibility-ledger.v1 cross-record and digest invariants."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import release_inspect
from validate_platform_lock import validate as validate_lock


def validate(ledger: dict[str, Any]) -> list[str]:
    if not isinstance(ledger, dict):
        return ["$: ledger root must be a mapping"]
    errors: list[str] = []
    if ledger.get("ledgerVersion") != "compatibility-ledger.v1":
        errors.append("$.ledgerVersion: must equal compatibility-ledger.v1")
    records = ledger.get("platformLocks")
    if not isinstance(records, dict):
        return errors + ["$.platformLocks: must be a mapping"]
    for digest, record in records.items():
        lock = record.get("platformLock") if isinstance(record, dict) else None
        if not isinstance(lock, dict):
            errors.append(f"$.platformLocks.{digest}.platformLock: must be a mapping")
            continue
        errors.extend(f"$.platformLocks.{digest}.platformLock{error[1:]}"
                      for error in validate_lock(lock).errors)
        actual = release_inspect.canonical_digest(lock)
        if digest != actual:
            errors.append(f"$.platformLocks.{digest}: key does not match canonical platform-lock digest {actual}")
        release_artifacts = record.get("releaseArtifacts") or []
        if not isinstance(release_artifacts, list):
            errors.append(f"$.platformLocks.{digest}.releaseArtifacts: must be a list")
            continue
        components = lock.get("components") if isinstance(lock.get("components"), dict) else {}
        for index, edge in enumerate(release_artifacts):
            if not isinstance(edge, dict):
                errors.append(f"$.platformLocks.{digest}.releaseArtifacts[{index}]: must be a mapping")
                continue
            component = components.get(edge.get("component"))
            artifacts = component.get("artifacts") if isinstance(component, dict) else None
            artifact_index = edge.get("artifactIndex")
            if (
                not isinstance(component, dict)
                or not isinstance(artifacts, list)
                or isinstance(artifact_index, bool)
                or not isinstance(artifact_index, int)
                or artifact_index < 0
                or artifact_index >= len(artifacts)
            ):
                errors.append(f"$.platformLocks.{digest}.releaseArtifacts[{index}]: does not resolve to a lock artifact")

    reverse = ledger.get("componentReleases")
    if not isinstance(reverse, dict):
        errors.append("$.componentReleases: must be a mapping")
    else:
        expected: dict[str, set[str]] = {}
        for digest, record in records.items():
            lock = record.get("platformLock") if isinstance(record, dict) else None
            components = lock.get("components") if isinstance(lock, dict) else None
            if not isinstance(components, dict):
                continue
            for component in components:
                expected.setdefault(component, set()).add(digest)
        for component in sorted(set(expected) | set(reverse)):
            raw_digests = reverse.get(component)
            if raw_digests is None:
                raw_digests = []
            if not isinstance(raw_digests, list) or not all(isinstance(d, str) for d in raw_digests):
                errors.append(f"$.componentReleases.{component}: must be a list of lock digests")
                continue
            if len(set(raw_digests)) != len(raw_digests):
                errors.append(f"$.componentReleases.{component}: contains duplicate lock digests")
                continue
            if set(raw_digests) != expected.get(component, set()):
                errors.append(f"$.componentReleases.{component}: must exactly reverse the platformLocks component edges")

    for collection, fields in (("upgradeEdges", ("fromLockDigest", "toLockDigest")), ("experimentalExclusions", ("lockDigest",))):
        entries = ledger.get(collection)
        if entries is None:
            entries = []
        if not isinstance(entries, list):
            errors.append(f"$.{collection}: must be a list")
            continue
        for index, edge in enumerate(entries):
            if not isinstance(edge, dict):
                errors.append(f"$.{collection}[{index}]: must be a mapping")
                continue
            for field in fields:
                if edge.get(field) not in records:
                    errors.append(f"$.{collection}[{index}].{field}: references an unknown platform-lock digest")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("ledger", type=Path)
    args = parser.parse_args(argv)
    try:
        ledger = release_inspect.load_ledger(args.ledger)
    except release_inspect.InspectError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    errors = validate(ledger)
    if errors:
        print(f"REFUSED: {len(errors)} compatibility ledger violation(s)", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print(f"PASS: {args.ledger} is a coherent compatibility-ledger.v1")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
