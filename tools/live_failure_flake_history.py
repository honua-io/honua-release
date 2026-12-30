#!/usr/bin/env python3
"""Persist live failure-suite run history and escalate flake-budget breaches."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import datetime as dt
from enum import Enum
import hashlib
import io
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable
import zipfile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from gate_validation import require_mapping, require_nonempty_str
from live_failure_flake_budget import (
    FlakeBudgetConfig,
    FlakeBudgetError,
    HISTORY_SCHEMA,
    load_config,
    max_consecutive_greens,
    parse_case_runs,
)
from live_failure_suite.cases import CASES

SUITE_SUMMARY_SCHEMA = "honua.live-failure-suite/v1"
HISTORY_FILENAME = "run-history.json"
MAX_HISTORY_ZIP_BYTES = 25 * 1024 * 1024
MAX_HISTORY_JSON_BYTES = 10 * 1024 * 1024
MIN_RETAINED_RUNS = 50
WORKFLOW_FILENAME = "live-failure-suite.yml"
ARTIFACT_PREFIX = "live-failure-suite-"

GhRunner = Callable[[list[str]], bytes]


@dataclass(frozen=True)
class RecordOptions:
    run_id: str
    recorded_at: str
    config: FlakeBudgetConfig


def _normalize_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    return value


def case_definition_sha256(case_id: str) -> str:
    if case_id not in CASES:
        raise FlakeBudgetError(f"unknown live-failure case id: {case_id}")
    payload = _normalize_value(asdict(CASES[case_id]))
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _verdict_from_status(status: str) -> str:
    normalized = status.strip().lower()
    if normalized == "pass":
        return "pass"
    if normalized == "skipped":
        return "skipped"
    if normalized == "rig_fault":
        return "error"
    return "fail"


def _data_loss_from_assertions(assertions: Any) -> bool | None:
    if not isinstance(assertions, list):
        return None
    for item in assertions:
        if not isinstance(item, dict) or item.get("name") != "data_integrity_probe":
            continue
        if item.get("executed") is not True:
            return None
        if item.get("passed") is True:
            return False
        detail = str(item.get("detail") or "").lower()
        return True if ("data loss" in detail or "checksum mismatch" in detail) else None
    return None


def _recovery_seconds(case: dict[str, Any]) -> float | None:
    value = case.get("recoverySeconds")
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def _build_case_run(case: Any, idx: int, options: RecordOptions) -> tuple[str, str, dict[str, Any]]:
    row = require_mapping(case, f"summary.cases[{idx}]", FlakeBudgetError)
    case_id = require_nonempty_str(row.get("caseId"), f"summary.cases[{idx}].caseId", FlakeBudgetError)
    status = require_nonempty_str(row.get("status"), f"summary.cases[{idx}].status", FlakeBudgetError)
    definition_sha = case_definition_sha256(case_id)
    run_entry: dict[str, Any] = {
        "runId": options.run_id,
        "recordedAt": options.recorded_at,
        "verdict": _verdict_from_status(status),
        "definitionSha256": definition_sha,
    }
    recovery = _recovery_seconds(row)
    if recovery is not None:
        run_entry["recoverySeconds"] = recovery
    data_loss = _data_loss_from_assertions(row.get("assertions"))
    if data_loss is not None:
        run_entry["dataLossDetected"] = data_loss
    return case_id, definition_sha, run_entry


def summary_to_case_runs(summary: Any, options: RecordOptions) -> dict[str, tuple[str, dict[str, Any]]]:
    raw = require_mapping(summary, "summary", FlakeBudgetError)
    if raw.get("schema") != SUITE_SUMMARY_SCHEMA:
        raise FlakeBudgetError(f"summary.schema: expected {SUITE_SUMMARY_SCHEMA}")
    raw_cases = raw.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise FlakeBudgetError("summary.cases: expected nonempty list")
    entries: dict[str, tuple[str, dict[str, Any]]] = {}
    for idx, case in enumerate(raw_cases):
        case_id, definition_sha, run_entry = _build_case_run(case, idx, options)
        if case_id in entries:
            raise FlakeBudgetError(f"summary.cases[{idx}].caseId: duplicate case {case_id}")
        entries[case_id] = (definition_sha, run_entry)
    return entries


def _index_prior_cases(prior_history: Any) -> dict[str, dict[str, Any]]:
    if prior_history is None:
        return {}
    raw = require_mapping(prior_history, "prior_history", FlakeBudgetError)
    if raw.get("schema") != HISTORY_SCHEMA:
        raise FlakeBudgetError(f"prior_history.schema: expected {HISTORY_SCHEMA}")
    raw_cases = raw.get("cases")
    if not isinstance(raw_cases, list):
        raise FlakeBudgetError("prior_history.cases: expected list")
    indexed: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(raw_cases):
        entry = require_mapping(item, f"prior_history.cases[{idx}]", FlakeBudgetError)
        case_id = require_nonempty_str(entry.get("caseId"), f"prior_history.cases[{idx}].caseId", FlakeBudgetError)
        if case_id in indexed:
            raise FlakeBudgetError(f"prior_history.cases[{idx}].caseId: duplicate case {case_id}")
        current_sha = case_definition_sha256(case_id) if case_id in CASES else require_nonempty_str(
            entry.get("currentDefinitionSha256"), f"prior_history.cases[{idx}].currentDefinitionSha256", FlakeBudgetError
        )
        indexed[case_id] = {
            "caseId": case_id,
            "currentDefinitionSha256": current_sha,
            "admittedGating": entry.get("admittedGating", False),
            "admittedDefinitionSha256": entry.get("admittedDefinitionSha256"),
            "runs": list(entry.get("runs") or []),
        }
    return indexed


def _finalize_case(entry: dict[str, Any], idx: int, config: FlakeBudgetConfig) -> dict[str, Any]:
    path = f"history.cases[{idx}]"
    current_sha = entry["currentDefinitionSha256"]
    prior_gating = entry.get("admittedGating", False)
    if type(prior_gating) is not bool:
        raise FlakeBudgetError(f"{path}.admittedGating: expected boolean")
    parsed_runs = parse_case_runs(entry["runs"], path)
    admitted_sha = entry.get("admittedDefinitionSha256")
    prior_matches = prior_gating and (
        admitted_sha == current_sha
        if isinstance(admitted_sha, str) and admitted_sha.strip()
        else all(run.definition_sha256 == current_sha for run in parsed_runs)
    )
    admitted = prior_matches or max_consecutive_greens(parsed_runs, current_sha, config) >= config.entry_consecutive_greens
    keep = max(config.rolling_window_runs, MIN_RETAINED_RUNS)
    finalized: dict[str, Any] = {
        "caseId": entry["caseId"],
        "currentDefinitionSha256": current_sha,
        "admittedGating": admitted,
        "runs": entry["runs"][-keep:],
    }
    if admitted:
        finalized["admittedDefinitionSha256"] = current_sha
    return finalized


def append_run_history(prior_history: Any, summary: Any, options: RecordOptions) -> dict[str, Any]:
    cases_by_id = _index_prior_cases(prior_history)
    new_runs = summary_to_case_runs(summary, options)
    for case_id, (definition_sha, run_entry) in new_runs.items():
        case_entry = cases_by_id.setdefault(
            case_id,
            {"caseId": case_id, "currentDefinitionSha256": definition_sha, "admittedGating": False, "runs": []},
        )
        case_entry["currentDefinitionSha256"] = definition_sha
        case_entry["runs"].append(run_entry)
    finalized = [_finalize_case(entry, idx, options.config) for idx, entry in enumerate(cases_by_id.values())]
    return {"schema": HISTORY_SCHEMA, "cases": finalized}


def _run_gh(args: list[str]) -> bytes:
    proc = subprocess.run(["gh", *args], capture_output=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise FlakeBudgetError(f"gh {' '.join(args[:2])} failed: {detail or proc.returncode}")
    return proc.stdout


def _read_history_member(archive: zipfile.ZipFile) -> dict[str, Any] | None:
    if HISTORY_FILENAME not in archive.namelist():
        return None
    if archive.getinfo(HISTORY_FILENAME).file_size > MAX_HISTORY_JSON_BYTES:
        raise FlakeBudgetError("prior run-history.json exceeds size limit")
    return json.loads(archive.read(HISTORY_FILENAME).decode("utf-8"))


def _extract_history_from_zip(raw_zip: bytes) -> dict[str, Any] | None:
    if len(raw_zip) > MAX_HISTORY_ZIP_BYTES:
        raise FlakeBudgetError("prior history artifact zip exceeds size limit")
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
            return _read_history_member(archive)
    except (zipfile.BadZipFile, UnicodeDecodeError, ValueError) as exc:
        raise FlakeBudgetError(f"prior run-history.json is unreadable: {exc}") from None


def _prior_history_for_run(repo: str, run_id: str, gh_call: GhRunner) -> dict[str, Any] | None:
    payload = json.loads(gh_call(["api", f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"]).decode("utf-8"))
    prefix = f"{ARTIFACT_PREFIX}{run_id}-"
    candidates = [
        item for item in payload.get("artifacts") or []
        if not item.get("expired") and str(item.get("name", "")).startswith(prefix)
    ]
    candidates.sort(key=lambda item: int(item.get("id", 0)), reverse=True)
    for artifact in candidates:
        raw_zip = gh_call(["api", f"repos/{repo}/actions/artifacts/{artifact['id']}/zip"])
        history = _extract_history_from_zip(raw_zip)
        if history is not None:
            return history
    return None


def fetch_prior_history(repo: str, exclude_run_id: str, gh_call: GhRunner = _run_gh) -> dict[str, Any] | None:
    endpoint = f"repos/{repo}/actions/workflows/{WORKFLOW_FILENAME}/runs?branch=trunk&status=completed&per_page=100"
    try:
        payload = json.loads(gh_call(["api", endpoint]).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FlakeBudgetError(f"failed to parse prior workflow runs: {exc}") from None
    for run in payload.get("workflow_runs") or []:
        run_id = str(run.get("id") or "")
        if not run_id or run_id == str(exclude_run_id):
            continue
        history = _prior_history_for_run(repo, run_id, gh_call)
        if history is not None:
            return history
    return None


def _issue_body(escalation: dict[str, Any], run_url: str) -> str:
    return (
        f"Live failure-suite case `{escalation['caseId']}` breached the configured flake budget.\n\n"
        f"- Reason: {escalation['reason']}\n"
        f"- Workflow run: {run_url}\n"
        "- Contract: `contracts/live-failure-flake-budget.json`\n"
    )


def _find_open_issue(title: str, gh_call: GhRunner) -> int | None:
    raw = gh_call(["issue", "list", "--state", "open", "--search", f'"{title}" in:title', "--json", "number,title"])
    issues = json.loads(raw.decode("utf-8"))
    for issue in issues:
        if issue.get("title") == title:
            return int(issue["number"])
    return None


def _ensure_missing_labels(labels: list[str], gh_call: GhRunner) -> None:
    if not labels:
        return
    existing_raw = json.loads(gh_call(["label", "list", "--limit", "100", "--json", "name"]).decode("utf-8"))
    existing = {str(item.get("name", "")) for item in existing_raw}
    for label in labels:
        if label not in existing:
            gh_call(["label", "create", label, "--description", "Live failure suite flake budget escalation"])


def _escalate_one(esc: dict[str, Any], run_url: str, gh_call: GhRunner) -> str:
    if esc.get("action") != "open_or_update_issue":
        raise FlakeBudgetError(f"unsupported escalation action: {esc.get('action')}")
    title = require_nonempty_str(esc.get("title"), "escalation.title", FlakeBudgetError)
    body = _issue_body(esc, run_url)
    existing = _find_open_issue(title, gh_call)
    if existing is not None:
        gh_call(["issue", "comment", str(existing), "--body", body])
        return f"commented:#{existing}"
    labels = [str(label) for label in esc.get("labels") or []]
    _ensure_missing_labels(labels, gh_call)
    create_args = ["issue", "create", "--title", title, "--body", body]
    for label in labels:
        create_args.extend(["--label", label])
    gh_call(create_args)
    return f"created:{title}"


def escalate_breaches(report: Any, run_url: str, gh_call: GhRunner = _run_gh) -> list[str]:
    raw = require_mapping(report, "report", FlakeBudgetError)
    escalations = raw.get("escalations") or []
    if not isinstance(escalations, list):
        raise FlakeBudgetError("report.escalations: expected list")
    return [
        _escalate_one(require_mapping(item, f"report.escalations[{idx}]", FlakeBudgetError), run_url, gh_call)
        for idx, item in enumerate(escalations)
    ]


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _cmd_record(args: argparse.Namespace) -> int:
    config = load_config(json.loads(args.config.read_text(encoding="utf-8")))
    summary = json.loads(args.summary.read_text(encoding="utf-8"))
    if args.prior_history is not None:
        prior = json.loads(args.prior_history.read_text(encoding="utf-8"))
    elif args.fetch_github_repo:
        prior = fetch_prior_history(args.fetch_github_repo, args.exclude_run_id or "")
    else:
        prior = None
    options = RecordOptions(run_id=args.run_id, recorded_at=args.recorded_at or _utc_now(), config=config)
    updated = append_run_history(prior, summary, options)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    return 0


def _cmd_escalate(args: argparse.Namespace) -> int:
    report = json.loads(args.report.read_text(encoding="utf-8"))
    escalate_breaches(report, args.run_url)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    rec = sub.add_parser("record", help="Append a live failure suite summary into run history.")
    rec.add_argument("--config", type=Path, required=True)
    rec.add_argument("--summary", type=Path, required=True)
    rec.add_argument("--run-id", required=True)
    rec.add_argument("--recorded-at", default="")
    rec.add_argument("--prior-history", type=Path)
    rec.add_argument("--fetch-github-repo", default="")
    rec.add_argument("--exclude-run-id", default="")
    rec.add_argument("--out", type=Path, required=True)
    rec.set_defaults(handler=_cmd_record)

    esc = sub.add_parser("escalate", help="Open or update tracking issues for flake-budget breaches.")
    esc.add_argument("--report", type=Path, required=True)
    esc.add_argument("--run-url", required=True)
    esc.set_defaults(handler=_cmd_escalate)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except (FlakeBudgetError, OSError, ValueError) as exc:
        print(f"flake-history FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
