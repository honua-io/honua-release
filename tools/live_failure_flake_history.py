#!/usr/bin/env python3
"""Persist live failure-suite run history and escalate flake-budget breaches."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
import datetime as dt
from enum import Enum
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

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
from live_failure_flake_github import (
    GH_TIMEOUT_SECONDS,
    GhRunner,
    HISTORY_ARTIFACT_PREFIX,
    HISTORY_FILENAME,
    HistoryQuery,
    MAX_HISTORY_JSON_BYTES,
    MAX_HISTORY_ZIP_BYTES,
    WORKFLOW_FILENAME,
    _run_gh,
    escalate_breaches,
    fetch_prior_history,
)
from live_failure_suite.cases import CASES

SUITE_REPORT_RE = re.compile(r"live-failure-suite-(\d+)-(\d+)")
SUITE_SUMMARY_SCHEMA = "honua.live-failure-suite/v1"
MIN_RETAINED_RUNS = 50


@dataclass(frozen=True)
class SuiteReport:
    attempt: int
    install: int
    summary: dict[str, Any]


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
    canonical = json.dumps(_normalize_value(asdict(CASES[case_id])), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _verdict_from_status(status: str) -> str:
    return {"pass": "pass", "skipped": "skipped", "rig_fault": "error"}.get(status.strip().lower(), "fail")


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
    if (recovery := _recovery_seconds(row)) is not None:
        run_entry["recoverySeconds"] = recovery
    if (data_loss := _data_loss_from_assertions(row.get("assertions"))) is not None:
        run_entry["dataLossDetected"] = data_loss
    return case_id, definition_sha, run_entry


def summary_to_case_runs(summary: Any, options: RecordOptions) -> dict[str, tuple[str, dict[str, Any]]]:
    raw = require_mapping(summary, "summary", FlakeBudgetError)
    if raw.get("schema") != SUITE_SUMMARY_SCHEMA or not isinstance(raw.get("cases"), list) or not raw["cases"]:
        raise FlakeBudgetError(f"summary: expected schema {SUITE_SUMMARY_SCHEMA} with nonempty cases list")
    entries: dict[str, tuple[str, dict[str, Any]]] = {}
    for idx, case in enumerate(raw["cases"]):
        case_id, definition_sha, run_entry = _build_case_run(case, idx, options)
        if case_id in entries:
            raise FlakeBudgetError(f"summary.cases[{idx}].caseId: duplicate case {case_id}")
        entries[case_id] = (definition_sha, run_entry)
    return entries


def read_suite_reports(root: Path) -> list[SuiteReport]:
    """The summary of every install of every attempt of a run, in the order in which the attempts ran."""
    reports = []
    for folder in root.iterdir():
        if (name := SUITE_REPORT_RE.fullmatch(folder.name)) is None:
            continue
        path = folder / "summary.json"
        if not path.is_file():
            print(f"::warning::{folder.name} has no summary.json, so no case of it is recorded", file=sys.stderr)
            continue
        summary = require_mapping(json.loads(path.read_text(encoding="utf-8")), folder.name, FlakeBudgetError)
        reports.append(SuiteReport(attempt=int(name[2]), install=int(name[1]), summary=summary))
    if not reports:
        raise FlakeBudgetError("no install of this run wrote a summary.json")
    return sorted(reports, key=lambda report: (report.attempt, report.install))


def _index_prior_cases(prior_history: Any) -> dict[str, dict[str, Any]]:
    if prior_history is None:
        return {}
    raw = require_mapping(prior_history, "prior_history", FlakeBudgetError)
    if raw.get("schema") != HISTORY_SCHEMA or not isinstance(raw.get("cases"), list):
        raise FlakeBudgetError(f"prior_history: expected schema {HISTORY_SCHEMA} with cases list")
    indexed: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(raw["cases"]):
        entry = require_mapping(item, f"prior_history.cases[{idx}]", FlakeBudgetError)
        case_id = require_nonempty_str(entry.get("caseId"), f"prior_history.cases[{idx}].caseId", FlakeBudgetError)
        if case_id in indexed:
            raise FlakeBudgetError(f"prior_history.cases[{idx}].caseId: duplicate case {case_id}")
        if case_id not in CASES:
            continue
        indexed[case_id] = {
            "caseId": case_id,
            "currentDefinitionSha256": case_definition_sha256(case_id),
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
        admitted_sha == current_sha if isinstance(admitted_sha, str) and admitted_sha.strip()
        else all(run.definition_sha256 == current_sha for run in parsed_runs)
    )
    admitted = prior_matches or max_consecutive_greens(parsed_runs, current_sha, config) >= config.entry_consecutive_greens
    retained = max(config.rolling_window_runs, MIN_RETAINED_RUNS)
    finalized: dict[str, Any] = {
        "caseId": entry["caseId"],
        "currentDefinitionSha256": current_sha,
        "admittedGating": admitted,
        "runs": entry["runs"][-retained:],
    }
    if admitted:
        finalized["admittedDefinitionSha256"] = current_sha
    return finalized


def append_run_history(prior_history: Any, summary: Any, options: RecordOptions) -> dict[str, Any]:
    cases_by_id = _index_prior_cases(prior_history)
    for case_id, (definition_sha, run_entry) in summary_to_case_runs(summary, options).items():
        case_entry = cases_by_id.setdefault(
            case_id,
            {"caseId": case_id, "currentDefinitionSha256": definition_sha, "admittedGating": False, "runs": []},
        )
        case_entry["currentDefinitionSha256"] = definition_sha
        if all(run.get("runId") != run_entry["runId"] for run in case_entry["runs"]):
            case_entry["runs"].append(run_entry)
    cases = [_finalize_case(entry, idx, options.config) for idx, entry in enumerate(cases_by_id.values())]
    return {"schema": HISTORY_SCHEMA, "cases": cases}


def append_reports(prior_history: Any, reports: list[SuiteReport], options: RecordOptions) -> Any:
    history = prior_history
    for report in reports:
        attempt = replace(options, run_id=f"{options.run_id}-{report.attempt}")
        history = append_run_history(history, report.summary, attempt)
    return history


def filter_escalations(report: Any, summaries: list[dict[str, Any]]) -> dict[str, Any]:
    raw_report = require_mapping(report, "report", FlakeBudgetError)
    escalations = raw_report.get("escalations")
    if escalations is None:
        return dict(raw_report)
    if not isinstance(escalations, list):
        raise FlakeBudgetError("report.escalations: expected list")
    executed = {case.get("caseId") for summary in summaries for case in summary["cases"]}
    filtered = [
        entry for idx, item in enumerate(escalations)
        if (entry := require_mapping(item, f"report.escalations[{idx}]", FlakeBudgetError)).get("caseId") in executed
    ]
    return {**raw_report, "escalations": filtered}


def _load_prior_history(args: argparse.Namespace) -> Any:
    if args.prior_history is not None:
        return json.loads(args.prior_history.read_text(encoding="utf-8"))
    if args.fetch_github_repo:
        query = HistoryQuery(args.fetch_github_repo, args.run_id, args.attempt)
        return fetch_prior_history(query)
    return None


def _cmd_record(args: argparse.Namespace) -> int:
    config = load_config(json.loads(args.config.read_text(encoding="utf-8")))
    reports = read_suite_reports(args.reports)
    prior = _load_prior_history(args)
    recorded_at = args.recorded_at or dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    options = RecordOptions(run_id=args.run_id, recorded_at=recorded_at, config=config)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(append_reports(prior, reports, options), indent=2) + "\n", encoding="utf-8")
    return 0


def _cmd_escalate(args: argparse.Namespace) -> int:
    report = json.loads(args.report.read_text(encoding="utf-8"))
    report = filter_escalations(report, [found.summary for found in read_suite_reports(args.reports)])
    escalate_breaches(report, args.run_url)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="Append the live failure suite reports of a run to the run history.")
    rec.add_argument("--config", type=Path, required=True)
    rec.add_argument("--reports", type=Path, required=True)
    rec.add_argument("--run-id", required=True)
    rec.add_argument("--recorded-at", default="")
    rec.add_argument("--prior-history", type=Path)
    rec.add_argument("--fetch-github-repo", default="")
    rec.add_argument("--attempt", type=int, default=1)
    rec.add_argument("--out", type=Path, required=True)
    rec.set_defaults(handler=_cmd_record)
    esc = sub.add_parser("escalate", help="Open or update tracking issues for flake-budget breaches.")
    esc.add_argument("--report", type=Path, required=True)
    esc.add_argument("--reports", type=Path, required=True)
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


__all__ = [
    "GH_TIMEOUT_SECONDS",
    "GhRunner",
    "HISTORY_ARTIFACT_PREFIX",
    "HISTORY_FILENAME",
    "HistoryQuery",
    "MAX_HISTORY_JSON_BYTES",
    "MAX_HISTORY_ZIP_BYTES",
    "MIN_RETAINED_RUNS",
    "RecordOptions",
    "SuiteReport",
    "SUITE_SUMMARY_SCHEMA",
    "WORKFLOW_FILENAME",
    "_run_gh",
    "append_reports",
    "append_run_history",
    "case_definition_sha256",
    "escalate_breaches",
    "fetch_prior_history",
    "filter_escalations",
    "main",
    "read_suite_reports",
    "summary_to_case_runs",
]


if __name__ == "__main__":
    raise SystemExit(main())
