#!/usr/bin/env python3
"""Fail-closed AI Guardrails compliance matrix validator and evidence-pack compiler."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request
from typing import Any, Callable

import jsonschema

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(ROOT / "certification") not in sys.path:
    sys.path.insert(0, str(ROOT / "certification"))

import ai_compliance_render as render  # noqa: E402
from ai_compliance_admission import AdmittedRows  # noqa: E402
import rc_gate_window as w  # noqa: E402
import release_promise as rp  # noqa: E402

DEFAULT_MATRIX = ROOT / "certification/ai-guardrails/compliance-matrix.v1.json"
DEFAULT_SCHEMA = ROOT / "certification/schemas/ai-compliance-matrix.v1.schema.json"
DEFAULT_CONTRACT = ROOT / "certification/release-promise.v1.json"

MANDATORY_FRAMEWORK_IDS: dict[str, frozenset[str]] = {
    "OWASP-ASI-2026": frozenset(f"ASI{i:02d}" for i in range(1, 11)),
    "OWASP-LLM-2025": frozenset(f"LLM{i:02d}" for i in range(1, 11)),
    "NIST-AI-RMF-1.0": frozenset({"GOVERN", "MAP", "MEASURE", "MANAGE"}),
    "NIST-AI-600-1": frozenset({
        "GENAI-INFOSEC", "GENAI-PRIVACY", "GENAI-CONFABULATION", "GENAI-VALUE-CHAIN",
    }),
    "NIST-CAISI-2026": frozenset(f"CAISI-TENET-{i}" for i in range(1, 5)),
    "MITRE-ATLAS": frozenset({
        "AML.T0051.000", "AML.T0051.001", "AML.T0058", "AML.T0053", "AML.T0054",
        "AML.T0024", "AML.T0048", "AML.T0010", "AML.T0047", "AML.T0029", "AML.T0034",
    }),
    "ISO-IEC-42001": frozenset({"Cl.6", "A.5", "A.6", "A.7", "A.8", "A.9"}),
    "EU-AI-ACT": frozenset({"Art.12", "Art.14", "Art.50"}),
}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class GateInputs:
    candidate: w.Candidate
    profile: str
    release_label: str
    now: dt.datetime


@dataclass(frozen=True)
class SourceReader:
    read_file: Callable[[str, str], str | None]


# Judges a control's evidence requirements: the failures, and the receipts that prove the rest.
RowEvidence = Callable[[dict[str, Any]], tuple[list[str], list[dict[str, Any]]]]


def validate_matrix(matrix: dict[str, Any], schema: dict[str, Any]) -> None:
    """Validate closed-world schema, unique IDs, public-claim gating, and framework coverage."""
    jsonschema.validate(instance=matrix, schema=schema)
    if set(matrix["frameworks"]) != set(MANDATORY_FRAMEWORK_IDS):
        raise ValueError("compliance matrix frameworks must match the exact mandatory framework set")
    seen_controls: set[str] = set()
    covered: dict[str, set[str]] = {fw: set() for fw in MANDATORY_FRAMEWORK_IDS}
    for control in matrix["controls"]:
        cid = control["controlId"]
        if cid in seen_controls:
            raise ValueError(f"duplicate controlId {cid}")
        seen_controls.add(cid)
        if control["publicClaimAllowed"] and control["status"] != "PROVEN_TODAY":
            raise ValueError(f"control {cid} cannot set publicClaimAllowed=true with status {control['status']}")
        if control["status"] == "PROVEN_TODAY" and not control["evidenceRequirements"]["promiseRows"]:
            raise ValueError(f"control {cid} with status PROVEN_TODAY requires at least one promiseRow")
        for fw, ids in control["mappings"].items():
            covered[fw].update(ids)
    for fw, required in MANDATORY_FRAMEWORK_IDS.items():
        missing = sorted(required - covered[fw])
        if missing:
            raise ValueError(f"compliance matrix missing mandatory {fw} IDs: {missing}")


def _assertions_match(doc: dict[str, Any], required: dict[str, Any]) -> bool:
    assertions = doc.get("assertions")
    if not isinstance(assertions, dict):
        return False
    return all(
        type(assertions.get(k)) is type(v) and assertions.get(k) == v
        for k, v in required.items()
    )


def _check_invariant(inv: dict[str, Any], reader: SourceReader) -> str | None:
    content = reader.read_file(inv["repo"], inv["path"])
    rule = inv["rule"]
    if content is None:
        return f"missing source file {inv['repo']}:{inv['path']}"
    if rule == "file_exists":
        return None
    pattern = inv["pattern"]
    if rule == "must_contain" and pattern not in content:
        return f"invariant must_contain failed for {inv['path']}: {pattern!r}"
    if rule == "must_not_contain" and pattern in content:
        return f"invariant must_not_contain failed for {inv['path']}: {pattern!r}"
    return None


def _receipt_hash(doc: dict[str, Any]) -> str:
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _verify_promise_row(
    row_id: str,
    required_assertions: dict[str, Any],
    context: tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], GateInputs],
) -> tuple[str | None, dict[str, Any] | None]:
    contract_by_id, records, inputs = context
    row = contract_by_id.get(row_id)
    if row is None:
        return f"unknown promise row {row_id}", None
    runs = records.get(row_id, [])
    outcome = rp.evaluate_row(row, runs, (inputs.candidate, inputs.now))
    if outcome.get("status") != "PASS":
        return f"promise row {row_id} status={outcome.get('status')}", None
    winning_doc = _select_receipt_doc(row, runs, outcome)
    if winning_doc is None or not _assertions_match(winning_doc, required_assertions):
        return f"promise row {row_id} missing required assertions", None
    run_ids = outcome.get("runs") or [0]
    bound = {
        "row": row_id,
        "workflow": row.get("workflow", "manifest-input"),
        "runId": run_ids[0],
        "observedAt": outcome["observedAt"],
        "receiptSha256": _receipt_hash(winning_doc),
        "status": "PASS",
    }
    return None, bound


def _select_receipt_doc(row: dict[str, Any], runs: list[dict[str, Any]], outcome: dict[str, Any]) -> dict[str, Any] | None:
    if row.get("source") == "manifest-input":
        if runs and runs[0].get("source") == "admitted-promise-gate":
            return {"row": row["id"], "status": "PASS", "assertions": dict(row.get("assertions") or {}),
                    "summarySha256": outcome.get("summarySha256", "")}
        docs = runs[0].get("reports", []) if runs else []
        return docs[0] if len(docs) == 1 else None
    run_id = (outcome.get("runs") or [None])[0]
    for run in runs:
        if run.get("id") == run_id and run.get("reports"):
            return run["reports"][0]
    return None


def contract_evidence(
    contract_by_id: dict[str, dict[str, Any]], records: dict[str, list[dict[str, Any]]], inputs: GateInputs,
) -> RowEvidence:
    """Evidence from the receipts of the promise v1 producers."""
    def _prove(reqs: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
        verdicts = [_verify_promise_row(row_id, reqs.get("requiredAssertions") or {}, (contract_by_id, records, inputs))
                    for row_id in reqs["promiseRows"]]
        return [err for err, _ in verdicts if err], [entry for _, entry in verdicts if entry]
    return _prove


def _verify_proven_control(
    reqs: dict[str, Any], evidence: RowEvidence, reader: SourceReader,
) -> tuple[list[str], list[dict[str, Any]], bool]:
    failures, bound = evidence(reqs)
    inv_errors = [err for inv in reqs["sourceInvariants"] if (err := _check_invariant(inv, reader))]
    return failures + inv_errors, bound, not inv_errors


def _evaluate_control(
    control: dict[str, Any], evidence: RowEvidence, reader: SourceReader,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    declared = control["status"]
    if declared == "PROVEN_TODAY":
        failures, bound, inv_passed = _verify_proven_control(control["evidenceRequirements"], evidence, reader)
    else:
        failures, bound, inv_passed = [], [], True
    drifted = declared == "PROVEN_TODAY" and bool(failures)
    refs = [f"{b['row']}#run-{b['runId']}" for b in bound]
    result = {
        "controlId": control["controlId"],
        "title": control["title"],
        "declaredStatus": declared,
        "verifiedStatus": "DRIFT_DETECTED" if drifted else declared,
        "publicClaimAllowed": control["publicClaimAllowed"] and not drifted,
        "evidenceRefs": refs,
        "sourceInvariantsPassed": inv_passed,
        "mappings": control["mappings"],
        "failures": failures,
        "drifted": drifted,
    }
    return result, bound


def evaluate_matrix(
    matrix: dict[str, Any], context: tuple[RowEvidence, GateInputs], reader: SourceReader,
) -> tuple[dict[str, Any], list[str]]:
    """Evaluate all controls, returning the evidence pack and blocking error reasons."""
    evidence, inputs = context
    matrix_sha = "sha256:" + hashlib.sha256(
        json.dumps(matrix, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    evaluated: list[dict[str, Any]] = []
    receipts: dict[tuple[str, str], dict[str, Any]] = {}
    for control in matrix["controls"]:
        item, bound = _evaluate_control(control, evidence, reader)
        evaluated.append(item)
        for entry in bound:
            receipts[entry["row"], entry["workflow"]] = entry
    pack = render.build_evidence_pack(
        {
            "releaseLabel": inputs.release_label,
            "profile": inputs.profile,
            "generatedAt": inputs.now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "disclaimer": matrix["disclaimer"],
            "candidate": {
                "serverSha": inputs.candidate.server_sha,
                "imageDigest": inputs.candidate.server_digest,
                "platformLockDigest": inputs.candidate.platform_lock,
                "complianceMatrixSha256": matrix_sha,
            },
        },
        evaluated,
        list(receipts.values()),
    )
    errors = _blocking_errors(pack, inputs.profile)
    return pack, errors


def _blocking_errors(pack: dict[str, Any], profile: str) -> list[str]:
    errors: list[str] = []
    for ctrl in pack["controls"]:
        if ctrl["verifiedStatus"] == "DRIFT_DETECTED":
            errors.append(f"DRIFT_DETECTED:{ctrl['controlId']}:{'; '.join(ctrl['failures'])}")
    if profile == "ga" and pack["summary"]["P0_PRE_GA"] > 0:
        p0_ids = [c["controlId"] for c in pack["controls"] if c["declaredStatus"] == "P0_PRE_GA"]
        errors.append(f"P0_UNRESOLVED_FOR_GA:{','.join(p0_ids)}")
    return errors


def _github_source_reader(server_sha: str, token: str) -> SourceReader:
    def _read(repo: str, path: str) -> str | None:
        if repo != "honua-io/honua-server":
            return None
        url = f"{w.API}/repos/{repo}/contents/{path}?ref={server_sha}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.raw",
                "User-Agent": "honua-release-ai-compliance",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read().decode("utf-8")
        except (urllib.error.URLError, OSError):
            return None
    return SourceReader(_read)


def _local_source_reader(source_root: Path) -> SourceReader:
    def _read(repo: str, path: str) -> str | None:
        del repo
        target = (source_root / path).resolve()
        if not target.is_file() or not target.is_relative_to(source_root.resolve()):
            return None
        return target.read_text(encoding="utf-8")
    return SourceReader(_read)


def _load_local_records(
    receipts_dir: Path, contract_by_id: dict[str, dict[str, Any]], now: dt.datetime
) -> dict[str, list[dict[str, Any]]]:
    records: dict[str, list[dict[str, Any]]] = {}
    stamp = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    for row_id, row in contract_by_id.items():
        path = receipts_dir / row["receipt"]
        if not path.is_file():
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        if row.get("source") == "manifest-input":
            records[row_id] = [{"source": "manifest-input", "actor": "mikemcdougall", "reports": [doc]}]
            continue
        obs = str(doc.get("observedAt") or stamp)
        records[row_id] = [{
            "id": 1, "status": "completed", "conclusion": "success",
            "head_branch": "trunk", "event": "workflow_dispatch",
            "path": f".github/workflows/{row['workflow']}",
            "run_started_at": obs, "updated_at": obs, "reports": [doc],
        }]
    return records


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, default=DEFAULT_MATRIX)
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    parser.add_argument("--check-matrix-only", action="store_true")
    parser.add_argument("--server-sha", default="")
    parser.add_argument("--server-digest", default="")
    parser.add_argument("--platform-lock", default="")
    parser.add_argument("--profile", choices=("rc", "ga"), default="rc")
    parser.add_argument("--release-label", default="unreleased")
    evidence = parser.add_mutually_exclusive_group()
    evidence.add_argument("--receipts-dir", type=Path, default=None)
    evidence.add_argument("--admission-report", type=Path, default=None,
                          help="gate-window.json that admitted the candidate; replaces the promise v1 receipts")
    parser.add_argument("--source-root", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, default=Path("compliance-out"))
    parser.add_argument("--receipt-out", type=Path, default=None)
    return parser.parse_args(argv)


def _collected_records(matrix: dict[str, Any], contract_by_id: dict[str, dict[str, Any]], now: dt.datetime) -> dict:
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        raise SystemExit("GH_TOKEN is required without --receipts-dir or --admission-report")
    needed_ids = {r for c in matrix["controls"] if c["status"] == "PROVEN_TODAY"
                  for r in c["evidenceRequirements"]["promiseRows"]}
    needed_rows = [contract_by_id[rid] for rid in sorted(needed_ids) if rid in contract_by_id]
    return rp.collect(needed_rows, token, now, {rp.SECURITY_SUMMARY_ROW: rp._admitted_security_summary(token, now)})


def _row_evidence(args: argparse.Namespace, matrix: dict[str, Any], inputs: GateInputs) -> RowEvidence:
    if args.admission_report is not None:
        report = json.loads(args.admission_report.read_text(encoding="utf-8"))
        return AdmittedRows(report, inputs.candidate, inputs.now)
    contract_by_id = {row["id"]: row for row in rp.load_contract(args.contract)}
    records = (_load_local_records(args.receipts_dir, contract_by_id, inputs.now) if args.receipts_dir is not None
               else _collected_records(matrix, contract_by_id, inputs.now))
    return contract_evidence(contract_by_id, records, inputs)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    matrix = json.loads(args.matrix.read_text(encoding="utf-8"))
    schema = json.loads(args.schema.read_text(encoding="utf-8"))
    validate_matrix(matrix, schema)
    if args.check_matrix_only:
        print(f"OK compliance matrix valid ({len(matrix['controls'])} controls, 8 frameworks)")
        return 0
    if not (SHA_RE.fullmatch(args.server_sha) and DIGEST_RE.fullmatch(args.server_digest)
            and DIGEST_RE.fullmatch(args.platform_lock)):
        raise SystemExit("candidate server_sha, server_digest, and platform_lock are required")
    candidate = w.Candidate(args.server_sha, args.server_digest, args.platform_lock)
    now = dt.datetime.now(dt.timezone.utc)
    inputs = GateInputs(candidate, args.profile, args.release_label, now)
    evidence = _row_evidence(args, matrix, inputs)
    reader = (_local_source_reader(args.source_root) if args.source_root is not None
              else _github_source_reader(args.server_sha, os.environ.get("GH_TOKEN", "")))
    pack, errors = evaluate_matrix(matrix, (evidence, inputs), reader)
    render.write_outputs(args.out_dir, pack, args.receipt_out)
    for err in errors:
        print(f"::error::{err}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
