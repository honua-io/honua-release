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
from live_failure_flake_budget import (FlakeBudgetConfig, FlakeBudgetError, HISTORY_SCHEMA, load_config,
                                       max_consecutive_greens, parse_case_runs)
from live_failure_suite.cases import CASES

SUITE_SUMMARY_SCHEMA = "honua.live-failure-suite/v1"
HISTORY_FILENAME = "run-history.json"
MAX_HISTORY_ZIP_BYTES = 25 * 1024 * 1024
MAX_HISTORY_JSON_BYTES = 10 * 1024 * 1024
MIN_RETAINED_RUNS = 50
WORKFLOW_FILENAME = "live-failure-suite.yml"
HISTORY_ARTIFACT_PREFIX = "live-failure-flake-history-"
SUITE_ARTIFACT_PREFIX = "live-failure-suite-"

GhRunner = Callable[[list[str]], bytes]


@dataclass(frozen=True)
class RecordOptions:
    run_id: str
    recorded_at: str
    config: FlakeBudgetConfig


@dataclass(frozen=True)
class HistoryQuery:
    repo: str
    current_run_id: str = ""
    current_attempt: int = 1


@dataclass(frozen=True)
class _GhContext:
    repo: str
    gh_call: GhRunner


def _normalize_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in value.items()}
    return [_normalize_value(item) for item in value] if isinstance(value, (list, tuple)) else value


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
        "runId": options.run_id, "recordedAt": options.recorded_at,
        "verdict": _verdict_from_status(status), "definitionSha256": definition_sha,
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
        if case_id not in CASES:
            continue
        indexed[case_id] = {
            "caseId": case_id, "currentDefinitionSha256": case_definition_sha256(case_id),
            "admittedGating": entry.get("admittedGating", False),
            "admittedDefinitionSha256": entry.get("admittedDefinitionSha256"), "runs": list(entry.get("runs") or []),
        }
    return indexed


def _finalize_case(entry: dict[str, Any], idx: int, config: FlakeBudgetConfig) -> dict[str, Any]:
    path = f"history.cases[{idx}]"
    current_sha, prior_gating = entry["currentDefinitionSha256"], entry.get("admittedGating", False)
    if type(prior_gating) is not bool:
        raise FlakeBudgetError(f"{path}.admittedGating: expected boolean")
    parsed_runs = parse_case_runs(entry["runs"], path)
    admitted_sha = entry.get("admittedDefinitionSha256")
    prior_matches = prior_gating and (
        admitted_sha == current_sha if isinstance(admitted_sha, str) and admitted_sha.strip()
        else all(run.definition_sha256 == current_sha for run in parsed_runs)
    )
    admitted = prior_matches or max_consecutive_greens(parsed_runs, current_sha, config) >= config.entry_consecutive_greens
    keep = max(config.rolling_window_runs, MIN_RETAINED_RUNS)
    finalized: dict[str, Any] = {
        "caseId": entry["caseId"], "currentDefinitionSha256": current_sha,
        "admittedGating": admitted, "runs": entry["runs"][-keep:],
    }
    if admitted:
        finalized["admittedDefinitionSha256"] = current_sha
    return finalized


def append_run_history(prior_history: Any, summary: Any, options: RecordOptions) -> dict[str, Any]:
    cases_by_id = _index_prior_cases(prior_history)
    for case_id, (definition_sha, run_entry) in summary_to_case_runs(summary, options).items():
        case_entry = cases_by_id.setdefault(
            case_id, {"caseId": case_id, "currentDefinitionSha256": definition_sha, "admittedGating": False, "runs": []},
        )
        case_entry["currentDefinitionSha256"] = definition_sha
        case_entry["runs"].append(run_entry)
    return {"schema": HISTORY_SCHEMA, "cases": [_finalize_case(e, i, options.config) for i, e in enumerate(cases_by_id.values())]}


def _run_gh(args: list[str]) -> bytes:
    proc = subprocess.Popen(["gh", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    out = proc.stdout.read(MAX_HISTORY_ZIP_BYTES + 1)
    if len(out) > MAX_HISTORY_ZIP_BYTES:
        proc.kill()
        proc.wait()
        raise FlakeBudgetError(f"gh {' '.join(args[:2])} output exceeds size limit")
    err = proc.stderr.read(65536)
    if proc.wait() != 0:
        detail = err.decode("utf-8", errors="replace").strip()
        raise FlakeBudgetError(f"gh {' '.join(args[:2])} failed: {detail or proc.returncode}")
    return out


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


def _artifact_attempt(name: str, run_id: str) -> tuple[int, bool] | None:
    for prefix, dedicated in ((HISTORY_ARTIFACT_PREFIX, True), (SUITE_ARTIFACT_PREFIX, False)):
        full = f"{prefix}{run_id}-"
        suffix = name[len(full):] if name.startswith(full) else ""
        if suffix.isdigit() and int(suffix) >= 1:
            return int(suffix), dedicated
    return None


def _artifact_recency(artifact: dict[str, Any]) -> tuple[str, int]:
    return (str(artifact.get("created_at") or ""), int(artifact.get("id") or 0))


def _run_artifacts(ctx: _GhContext, run_id: str, max_attempt: int | None = None) -> list[dict[str, Any]]:
    payload = json.loads(ctx.gh_call(["api", f"repos/{ctx.repo}/actions/runs/{run_id}/artifacts?per_page=100"]).decode("utf-8"))
    by_attempt: dict[int, tuple[bool, int, dict[str, Any]]] = {}
    for item in payload.get("artifacts") or []:
        parsed = None if item.get("expired") else _artifact_attempt(str(item.get("name", "")), run_id)
        if parsed is None or (max_attempt is not None and parsed[0] >= max_attempt):
            continue
        attempt, dedicated = parsed
        rank = (dedicated, int(item.get("id") or 0))
        if attempt not in by_attempt or rank > by_attempt[attempt][:2]:
            by_attempt[attempt] = (dedicated, rank[1], item)
    return [by_attempt[att][2] for att in sorted(by_attempt, reverse=True)]


def _load_artifact_history(ctx: _GhContext, artifact: dict[str, Any]) -> dict[str, Any] | None:
    size = artifact.get("size_in_bytes")
    if type(size) is not int or size <= 0 or size > MAX_HISTORY_ZIP_BYTES:
        raise FlakeBudgetError(f"prior history artifact {artifact.get('name')} has invalid size_in_bytes: {size}")
    return _extract_history_from_zip(ctx.gh_call(["api", f"repos/{ctx.repo}/actions/artifacts/{artifact['id']}/zip"]))


def _try_artifacts(ctx: _GhContext, artifacts: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((h for art in artifacts if (h := _load_artifact_history(ctx, art)) is not None), None)


def _pop_newer_history(ctx: _GhContext, own: list[dict[str, Any]], cutoff: tuple[str, int]) -> dict[str, Any] | None:
    while own and _artifact_recency(own[0]) >= cutoff:
        if (history := _load_artifact_history(ctx, own.pop(0))) is not None:
            return history
    return None


def _completed_runs(query: HistoryQuery, gh_call: GhRunner) -> list[dict[str, Any]]:
    endpoint = f"repos/{query.repo}/actions/workflows/{WORKFLOW_FILENAME}/runs?branch=trunk&status=completed&per_page=100"
    try:
        payload = json.loads(gh_call(["api", endpoint]).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FlakeBudgetError(f"failed to parse prior workflow runs: {exc}") from None
    runs = [r for r in (payload.get("workflow_runs") or []) if r.get("id") and str(r.get("id")) != query.current_run_id]
    runs.sort(key=lambda r: (str(r.get("updated_at") or ""), int(r["id"])), reverse=True)
    return runs


def fetch_prior_history(query: HistoryQuery, gh_call: GhRunner = _run_gh) -> dict[str, Any] | None:
    ctx, runs = _GhContext(query.repo, gh_call), _completed_runs(query, gh_call)
    own = _run_artifacts(ctx, query.current_run_id, query.current_attempt) if query.current_run_id and query.current_attempt > 1 else []
    for run in runs:
        run_id, run_updated = str(run["id"]), str(run.get("updated_at") or "")
        if run_updated and (history := _pop_newer_history(ctx, own, (run_updated, 0))) is not None:
            return history
        candidates = _run_artifacts(ctx, run_id)
        if candidates and (history := _pop_newer_history(ctx, own, _artifact_recency(candidates[0]))) is not None:
            return history
        if (history := _try_artifacts(ctx, candidates)) is not None:
            return history
        if candidates:
            print(f"::warning::Prior live-failure-suite run {run_id} had no {HISTORY_FILENAME}; skipping it", file=sys.stderr)
    if (history := _try_artifacts(ctx, own)) is not None:
        return history
    if runs or query.current_attempt > 1:
        print(f"::warning::Prior live-failure-suite runs exist on trunk, but none retained a usable {HISTORY_FILENAME}; starting fresh", file=sys.stderr)
    return None


def _issue_body(escalation: dict[str, Any], run_url: str) -> str:
    return (
        f"Live failure-suite case `{escalation['caseId']}` breached the configured flake budget.\n\n"
        f"- Reason: {escalation['reason']}\n"
        f"- Workflow run: {run_url}\n"
        "- Contract: `contracts/live-failure-flake-budget.json`\n"
    )


def _find_open_issue(title: str, gh_call: GhRunner) -> int | None:
    issues = json.loads(gh_call(["issue", "list", "--state", "open", "--search", f'"{title}" in:title', "--json", "number,title"]).decode("utf-8"))
    return next((int(issue["number"]) for issue in issues if issue.get("title") == title), None)


def _ensure_missing_labels(labels: list[str], gh_call: GhRunner) -> None:
    if not labels:
        return
    existing = {str(item.get("name", "")) for item in json.loads(gh_call(["label", "list", "--limit", "100", "--json", "name"]).decode("utf-8"))}
    for label in labels:
        if label not in existing:
            gh_call(["label", "create", label, "--description", "Live failure suite flake budget escalation"])


def _escalate_one(esc: dict[str, Any], run_url: str, gh_call: GhRunner) -> str:
    if esc.get("action") != "open_or_update_issue":
        raise FlakeBudgetError(f"unsupported escalation action: {esc.get('action')}")
    title = require_nonempty_str(esc.get("title"), "escalation.title", FlakeBudgetError)
    body, existing = _issue_body(esc, run_url), _find_open_issue(title, gh_call)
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
    escalations = require_mapping(report, "report", FlakeBudgetError).get("escalations") or []
    if not isinstance(escalations, list):
        raise FlakeBudgetError("report.escalations: expected list")
    return [_escalate_one(require_mapping(item, f"report.escalations[{idx}]", FlakeBudgetError), run_url, gh_call)
            for idx, item in enumerate(escalations)]


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _cmd_record(args: argparse.Namespace) -> int:
    config = load_config(json.loads(args.config.read_text(encoding="utf-8")))
    summary = json.loads(args.summary.read_text(encoding="utf-8"))
    if args.prior_history is not None:
        prior = json.loads(args.prior_history.read_text(encoding="utf-8"))
    else:
        prior = fetch_prior_history(HistoryQuery(args.fetch_github_repo, args.current_run_id or "", args.current_attempt)) if args.fetch_github_repo else None
    options = RecordOptions(run_id=args.run_id, recorded_at=args.recorded_at or _utc_now(), config=config)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(append_run_history(prior, summary, options), indent=2) + "\n", encoding="utf-8")
    return 0


def _cmd_escalate(args: argparse.Namespace) -> int:
    escalate_breaches(json.loads(args.report.read_text(encoding="utf-8")), args.run_url)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="Append a live failure suite summary into run history.")
    for flag, kw in (("--config", {"type": Path, "required": True}), ("--summary", {"type": Path, "required": True}),
                     ("--run-id", {"required": True}), ("--recorded-at", {"default": ""}),
                     ("--prior-history", {"type": Path}), ("--fetch-github-repo", {"default": ""}),
                     ("--current-run-id", {"default": ""}), ("--current-attempt", {"type": int, "default": 1}),
                     ("--out", {"type": Path, "required": True})):
        rec.add_argument(flag, **kw)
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
