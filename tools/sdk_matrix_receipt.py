#!/usr/bin/env python3
"""Summarize SDK x protocol matrix runs, render scorecards, and emit candidate-bound receipts."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime as dt
import json
from pathlib import Path
import re
import sys

import yaml

from candidate_lock import PinnedCandidate, resolve_pins, validate_lock
from kept_gate_receipt import ensure_lock

RECEIPT_SCHEMA = "honua.sdk-matrix-receipt/v1"
SUMMARY_SCHEMA = "honua.sdk-matrix-summary/v1"
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
TIER_LABELS = {
    "ga": "GA (required)",
    "preview": "preview (advisory)",
    "experimental": "experimental (advisory)",
}


@dataclass(frozen=True)
class ReceiptBinding:
    lock_path: Path
    lock_digest: str
    out_path: Path


def _tier_counts(results: list[dict], tier: str) -> tuple[int, int]:
    rows = [r for r in results if r["tier"] == tier]
    failures = sum(1 for r in rows if r.get("conclusion") != "success")
    return len(rows), failures


def summarize_results(plan: dict, results: list[dict]) -> dict:
    ga_total, ga_failed = _tier_counts(results, "ga")
    preview_total, preview_warnings = _tier_counts(results, "preview")
    exp_total, exp_warnings = _tier_counts(results, "experimental")
    return {
        "schema": SUMMARY_SCHEMA,
        "overall_status": "pass" if ga_failed == 0 else "fail",
        "scope": plan["scope"],
        "target_mode": plan["target_mode"],
        "client_ref_mode": plan.get("client_ref_mode", "trunk"),
        "targets": plan["targets"],
        "notes": plan["notes"],
        "counts": {
            "total": len(results),
            "ga_total": ga_total,
            "ga_passed": ga_total - ga_failed,
            "ga_failed": ga_failed,
            "preview_total": preview_total,
            "preview_warnings": preview_warnings,
            "experimental_total": exp_total,
            "experimental_warnings": exp_warnings,
        },
        "results": results,
    }


def render_markdown(summary: dict) -> str:
    counts = summary["counts"]
    lines = [
        f"## SDK × Protocol Matrix — `{summary['overall_status'].upper()}`",
        "",
        f"- **Scope:** `{summary['scope']}` · **Server Targets:** `{summary['target_mode']}`"
        f" · **Client Refs:** `{summary.get('client_ref_mode', 'trunk')}`",
        f"- **GA Required:** `{counts['ga_passed']}/{counts['ga_total']}` passed"
        f" · **Preview (Advisory):** `{counts.get('preview_total', 0) - counts.get('preview_warnings', 0)}/{counts.get('preview_total', 0)}` green"
        f" · **Experimental (Advisory):** `{counts['experimental_total'] - counts['experimental_warnings']}/{counts['experimental_total']}` green",
    ]
    for note in summary.get("notes") or []:
        lines.append(f"- **Note:** {note}")
    lines += [
        "",
        "| Client | Tier | Server Target | Client Ref | Mode | Conclusion | Run |",
        "| :--- | :---: | :---: | :--- | :---: | :---: | :--- |",
    ]
    for row in summary["results"]:
        tier = TIER_LABELS.get(row["tier"], row["tier"])
        run_link = f"[#{row['run_id']}]({row['run_url']})" if row.get("run_id") and row.get("run_url") else "—"
        conclusion = row.get("conclusion") or row.get("status") or "unknown"
        lines.append(
            f"| `{row['client_id']}` | {tier} | `{row['server_target']}` | `{row['ref']}` | `{row['mode']}` | `{conclusion}` | {run_link} |"
        )
    return "\n".join(lines) + "\n"


def _require_pinned_match(summary: dict, server_sha: str, image_digest: str) -> None:
    targets = summary.get("targets") or []
    matched = [
        t for t in targets
        if isinstance(t, dict)
        and t.get("label") == "pinned"
        and t.get("server_sha") == server_sha
        and str(t.get("server_image") or "").endswith("@" + image_digest)
    ]
    if not matched:
        raise ValueError("summary did not exercise the manifest-pinned candidate server image and SHA")


def manifest_component_sha(manifest: dict, component_key: str) -> str:
    components = (manifest or {}).get("components") or {}
    experimental = (manifest or {}).get("experimental") or {}
    entry = components.get(component_key) or experimental.get(component_key)
    sha = str((entry or {}).get("sha") or "")
    if not SHA_RE.fullmatch(sha):
        raise ValueError(f"manifest component {component_key!r} lacks an immutable 40-char sha")
    return sha


def _require_pinned_clients(summary: dict, manifest: dict) -> None:
    if summary.get("client_ref_mode") != "pinned":
        raise ValueError("candidate-bound receipt requires client_ref_mode='pinned' (moving trunk is advisory only)")
    rows = [r for r in (summary.get("results") or []) if isinstance(r, dict) and r.get("server_target") == "pinned"]
    ga_rows = [r for r in rows if r.get("tier") == "ga"]
    if not ga_rows or any(r.get("conclusion") != "success" for r in ga_rows):
        raise ValueError("candidate-bound receipt requires passing pinned GA client results")
    for row in rows:
        component_key = str(row.get("manifest_component") or "").strip()
        expected_sha = manifest_component_sha(manifest, component_key)
        if row.get("client_sha") != expected_sha:
            raise ValueError(f"client {row.get('client_id')!r} sha {row.get('client_sha')!r} does not match manifest {expected_sha!r}")


def _receipt_rows(summary: dict) -> list[dict]:
    fields = ("client_id", "manifest_component", "tier", "mode", "server_target", "ref", "client_sha", "run_id", "run_url", "conclusion")
    return [{key: row.get(key) for key in fields} for row in (summary.get("results") or []) if isinstance(row, dict)]


def build_receipt(summary: dict, manifest_path: Path, binding: ReceiptBinding) -> dict:
    if not isinstance(summary, dict) or summary.get("schema") != SUMMARY_SCHEMA:
        raise ValueError(f"summary schema must be {SUMMARY_SCHEMA!r}")
    if summary.get("overall_status") != "pass":
        raise ValueError("only a passing SDK matrix summary can emit a candidate-bound receipt")
    if not DIGEST_RE.fullmatch(binding.lock_digest):
        raise ValueError("platform_lock_digest must be a sha256:<64hex> digest")
    raw = manifest_path.read_bytes()
    manifest = yaml.safe_load(raw)
    pins = resolve_pins(manifest, ("server",))
    ensure_lock(binding.lock_path, manifest_path)
    validate_lock(binding.lock_path.read_bytes(), binding.lock_digest, PinnedCandidate(raw, pins))
    server_sha, image_digest = pins["server"]["sha"], pins["server"]["digest"]
    if not SHA_RE.fullmatch(server_sha) or not DIGEST_RE.fullmatch(image_digest):
        raise ValueError("manifest server pin must carry an immutable SHA and digest")
    _require_pinned_match(summary, server_sha, image_digest)
    _require_pinned_clients(summary, manifest)
    return {
        "schema": RECEIPT_SCHEMA,
        "status": "PASS",
        "serverSha": server_sha,
        "imageDigest": image_digest,
        "platformLockDigest": binding.lock_digest,
        "clientRefMode": "pinned",
        "scope": summary.get("scope"),
        "targetMode": summary.get("target_mode"),
        "observedAt": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "counts": summary.get("counts") or {},
        "results": _receipt_rows(summary),
    }


def emit_receipt(summary_path: Path, manifest_path: Path, binding: ReceiptBinding) -> dict:
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    receipt = build_receipt(summary, manifest_path, binding)
    binding.out_path.parent.mkdir(parents=True, exist_ok=True)
    binding.out_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--lock", type=Path, default=Path("platform-lock.json"))
    parser.add_argument("--lock-digest", required=True)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        emit_receipt(args.summary, args.manifest, ReceiptBinding(args.lock, args.lock_digest, args.out))
        return 0
    except (OSError, ValueError, LookupError, json.JSONDecodeError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
