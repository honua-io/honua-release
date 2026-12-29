#!/usr/bin/env python3
"""Verify vendored contract provenance manifests, SHA-256 digests, and staleness."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

MANIFEST_SCHEMA = "honua.vendored-contract-provenance/v1"
REPORT_SCHEMA = "honua.vendored-contract-provenance-report/v1"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REQUIRED_FIELDS = ("localPath", "producerRepo", "producerPath", "producerRef", "sha256", "pinnedAt", "sourceKind", "extractor")
VALID_SOURCE_KINDS = frozenset({"canonicalized-copy", "generated-surface"})


class ProvenanceError(ValueError):
    """Raised when vendored contract provenance or integrity verification fails."""


def _require_dict(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProvenanceError(f"{path}: expected object")
    return value


def _require_str(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProvenanceError(f"{path}: expected nonempty string")
    return value.strip()


def _parse_iso(value: Any, path: str) -> dt.datetime:
    raw = _require_str(value, path)
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProvenanceError(f"{path}: invalid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ProvenanceError(f"{path}: timestamp must include timezone")
    return parsed.astimezone(dt.timezone.utc)


def _sha256_digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _safe_relative_path(repo_root: Path, rel: str, path: str) -> Path:
    candidate = Path(rel)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ProvenanceError(f"{path}: path must stay relative within repo root: {rel}")
    root_resolved = repo_root.resolve()
    resolved = (root_resolved / candidate).resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise ProvenanceError(f"{path}: path escapes repo root: {rel}")
    return resolved


def _discover_contracts(repo_root: Path, manifest: dict[str, Any]) -> set[str]:
    roots = manifest.get("contractRoots")
    if not isinstance(roots, list) or not roots or any(not isinstance(r, str) or not r.strip() for r in roots):
        raise ProvenanceError("manifest.contractRoots: expected nonempty list of relative directories")
    ignored = set(manifest.get("ignoredBasenames") or [])
    discovered: set[str] = set()
    for idx, rel_root in enumerate(roots):
        target = _safe_relative_path(repo_root, rel_root, f"manifest.contractRoots[{idx}]")
        if not target.is_dir():
            raise ProvenanceError(f"manifest.contractRoots: directory does not exist: {rel_root}")
        for item in target.rglob("*.json"):
            if item.is_file() and item.name not in ignored:
                discovered.add(item.relative_to(repo_root.resolve()).as_posix())
    if not discovered:
        raise ProvenanceError("manifest.contractRoots: no vendored contract files discovered")
    return discovered


def _verify_entry(repo_root: Path, entry: Any, idx: int) -> dict[str, Any]:
    path = f"manifest.contracts[{idx}]"
    item = _require_dict(entry, path)
    for field in REQUIRED_FIELDS:
        _require_str(item.get(field), f"{path}.{field}")
    local_rel = item["localPath"]
    local_path = _safe_relative_path(repo_root, local_rel, f"{path}.localPath")
    if not local_path.is_file():
        raise ProvenanceError(f"{path}.localPath: file missing: {local_rel}")
    if not SHA_RE.fullmatch(item["producerRef"]):
        raise ProvenanceError(f"{path}.producerRef: expected 40 lowercase hex characters")
    if not DIGEST_RE.fullmatch(item["sha256"]):
        raise ProvenanceError(f"{path}.sha256: expected sha256:<64hex>")
    if item["sourceKind"] not in VALID_SOURCE_KINDS:
        raise ProvenanceError(f"{path}.sourceKind: expected one of {sorted(VALID_SOURCE_KINDS)}")
    actual_digest = _sha256_digest(local_path)
    if actual_digest != item["sha256"]:
        raise ProvenanceError(
            f"{path}.sha256: mismatch for {local_rel} (expected {item['sha256']}, got {actual_digest})"
        )
    pinned_at = _parse_iso(item["pinnedAt"], f"{path}.pinnedAt")
    max_age = item.get("maxAgeDays")
    if type(max_age) is not int or max_age < 1:
        raise ProvenanceError(f"{path}.maxAgeDays: expected positive integer")
    return {
        "localPath": local_rel,
        "producerRepo": item["producerRepo"],
        "producerRef": item["producerRef"],
        "pinnedAt": pinned_at,
        "maxAgeDays": max_age,
    }


def verify_provenance(repo_root: Path, manifest: Any) -> list[dict[str, Any]]:
    data = _require_dict(manifest, "manifest")
    if data.get("schema") != MANIFEST_SCHEMA:
        raise ProvenanceError(f"manifest.schema: expected {MANIFEST_SCHEMA}")
    discovered = _discover_contracts(repo_root, data)
    raw_entries = data.get("contracts")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ProvenanceError("manifest.contracts: expected nonempty list")
    verified: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, entry in enumerate(raw_entries):
        record = _verify_entry(repo_root, entry, idx)
        if record["localPath"] in seen:
            raise ProvenanceError(f"manifest.contracts[{idx}].localPath: duplicate entry {record['localPath']}")
        seen.add(record["localPath"])
        verified.append(record)
    missing = sorted(discovered - seen)
    if missing:
        raise ProvenanceError("missing provenance entry for vendored contract(s): " + ", ".join(missing))
    extra = sorted(seen - discovered)
    if extra:
        raise ProvenanceError("provenance entry outside contractRoots: " + ", ".join(extra))
    return verified


def evaluate_staleness(verified: list[dict[str, Any]], now: dt.datetime) -> list[dict[str, Any]]:
    stale: list[dict[str, Any]] = []
    for record in verified:
        age_days = (now - record["pinnedAt"]).total_seconds() / 86400.0
        if age_days > record["maxAgeDays"]:
            stale.append({
                "localPath": record["localPath"],
                "producerRepo": record["producerRepo"],
                "ageDays": round(age_days, 1),
                "maxAgeDays": record["maxAgeDays"],
            })
    return stale


def _parse_now(raw: str | None) -> dt.datetime:
    if raw is None:
        return dt.datetime.now(dt.timezone.utc)
    return _parse_iso(raw, "--now")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode in ("verify", "staleness"):
        cmd = sub.add_parser(mode)
        cmd.add_argument("--root", type=Path, default=Path("."))
        cmd.add_argument("--manifest", type=Path, required=True)
        cmd.add_argument("--report-out", type=Path)
        if mode == "staleness":
            cmd.add_argument("--now", help="Optional ISO-8601 UTC reference clock")
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        verified = verify_provenance(args.root, manifest)
        stale = evaluate_staleness(verified, _parse_now(getattr(args, "now", None))) if args.mode == "staleness" else []
    except (ProvenanceError, OSError, ValueError) as exc:
        print(f"contract-provenance FAIL: {exc}", file=sys.stderr)
        return 1
    report = {
        "schema": REPORT_SCHEMA,
        "mode": args.mode,
        "status": "FAIL" if stale else "PASS",
        "verifiedCount": len(verified),
        "staleContracts": stale,
    }
    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if stale:
        summary = ", ".join(f"{item['localPath']} ({item['ageDays']}d > {item['maxAgeDays']}d)" for item in stale)
        print(f"contract-provenance STALE: {summary}", file=sys.stderr)
        return 1
    print(f"contract-provenance PASS: {len(verified)} vendored contract(s) verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
