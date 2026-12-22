#!/usr/bin/env python3
"""Evaluate live failure-suite flake budgets and the consecutive-green entry rule."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime as dt
from fractions import Fraction
import json
import math
from pathlib import Path
import sys
from typing import Any

from gate_validation import parse_utc_timestamp, require_mapping, require_nonempty_str

CONFIG_SCHEMA = "honua.live-failure-flake-budget/v1"
HISTORY_SCHEMA = "honua.live-failure-run-history/v1"
REPORT_SCHEMA = "honua.live-failure-flake-report/v1"
VALID_VERDICTS = frozenset({"pass", "fail", "skipped", "error", "timeout"})
RECOVERY_KEYS = ("recoverySeconds", "recoveryMinutes")


class FlakeBudgetError(ValueError):
    """Raised when flake-budget configuration or run history fails closed."""


@dataclass(frozen=True)
class FlakeBudgetConfig:
    rolling_window_runs: int
    min_runs_for_budget: int
    max_flake_rate: float
    entry_consecutive_greens: int
    require_recovery_metric: bool
    require_data_loss_check: bool
    escalation_labels: tuple[str, ...]
    escalation_action: str


@dataclass(frozen=True)
class CaseRun:
    run_id: str
    recorded_at: dt.datetime
    verdict: str
    definition_sha256: str
    recovery_value: float | None
    data_loss_detected: bool | None


def _require_mapping(value: Any, path: str) -> dict[str, Any]:
    return require_mapping(value, path, FlakeBudgetError)


def _require_str(value: Any, path: str) -> str:
    return require_nonempty_str(value, path, FlakeBudgetError)


def _require_pos_int(value: Any, path: str) -> int:
    if type(value) is not int or value < 1:
        raise FlakeBudgetError(f"{path}: expected positive integer")
    return value


def _require_bool(value: Any, path: str) -> bool:
    if type(value) is not bool:
        raise FlakeBudgetError(f"{path}: expected boolean")
    return value


def _parse_timestamp(value: Any, path: str) -> dt.datetime:
    return parse_utc_timestamp(value, path, FlakeBudgetError)


def _parse_recovery(raw: dict[str, Any], path: str) -> float | None:
    present = [key for key in RECOVERY_KEYS if key in raw and raw[key] is not None]
    if not present:
        return None
    value = raw[present[0]]
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise FlakeBudgetError(f"{path}.{present[0]}: expected finite nonnegative number")
    return float(value)


def load_config(data: Any) -> FlakeBudgetConfig:
    raw = _require_mapping(data, "config")
    if raw.get("schema") != CONFIG_SCHEMA:
        raise FlakeBudgetError(f"config.schema: expected {CONFIG_SCHEMA}")
    window = _require_pos_int(raw.get("rollingWindowRuns"), "config.rollingWindowRuns")
    min_runs = _require_pos_int(raw.get("minRunsForBudget"), "config.minRunsForBudget")
    if min_runs > window:
        raise FlakeBudgetError("config.minRunsForBudget: must not exceed rollingWindowRuns")
    max_flake = raw.get("maxFlakeRate")
    if type(max_flake) not in (int, float) or not math.isfinite(max_flake) or not 0.0 <= max_flake <= 1.0:
        raise FlakeBudgetError("config.maxFlakeRate: expected finite number in [0, 1]")
    labels = raw.get("escalationLabels")
    if not isinstance(labels, list) or not labels or any(not isinstance(item, str) or not item.strip() for item in labels):
        raise FlakeBudgetError("config.escalationLabels: expected nonempty list of strings")
    return FlakeBudgetConfig(
        rolling_window_runs=window,
        min_runs_for_budget=min_runs,
        max_flake_rate=float(max_flake),
        entry_consecutive_greens=_require_pos_int(raw.get("entryConsecutiveGreens"), "config.entryConsecutiveGreens"),
        require_recovery_metric=_require_bool(raw.get("requireRecoveryMetric"), "config.requireRecoveryMetric"),
        require_data_loss_check=_require_bool(raw.get("requireDataLossCheck"), "config.requireDataLossCheck"),
        escalation_labels=tuple(item.strip() for item in labels),
        escalation_action=_require_str(raw.get("escalationAction"), "config.escalationAction"),
    )


def _parse_case_runs(raw_runs: Any, case_path: str) -> list[CaseRun]:
    if not isinstance(raw_runs, list) or not raw_runs:
        raise FlakeBudgetError(f"{case_path}.runs: expected nonempty list")
    parsed: list[CaseRun] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw_runs):
        item = _require_mapping(entry, f"{case_path}.runs[{idx}]")
        run_id = _require_str(item.get("runId"), f"{case_path}.runs[{idx}].runId")
        if run_id in seen_ids:
            raise FlakeBudgetError(f"{case_path}.runs[{idx}].runId: duplicate run id {run_id}")
        seen_ids.add(run_id)
        verdict = _require_str(item.get("verdict"), f"{case_path}.runs[{idx}].verdict").lower()
        if verdict not in VALID_VERDICTS:
            raise FlakeBudgetError(f"{case_path}.runs[{idx}].verdict: unknown verdict {verdict}")
        data_loss = item.get("dataLossDetected")
        if data_loss is not None and type(data_loss) is not bool:
            raise FlakeBudgetError(f"{case_path}.runs[{idx}].dataLossDetected: expected boolean")
        parsed.append(CaseRun(
            run_id=run_id,
            recorded_at=_parse_timestamp(item.get("recordedAt"), f"{case_path}.runs[{idx}].recordedAt"),
            verdict=verdict,
            definition_sha256=_require_str(item.get("definitionSha256"), f"{case_path}.runs[{idx}].definitionSha256"),
            recovery_value=_parse_recovery(item, f"{case_path}.runs[{idx}]"),
            data_loss_detected=data_loss,
        ))
    times = [run.recorded_at for run in parsed]
    if times != sorted(times):
        raise FlakeBudgetError(f"{case_path}.runs: timestamps must be monotonic ascending")
    return parsed


def _run_satisfies_entry_checks(run: CaseRun, config: FlakeBudgetConfig) -> list[str]:
    reasons: list[str] = []
    if run.verdict != "pass":
        reasons.append(f"verdict={run.verdict}")
    if config.require_recovery_metric and run.recovery_value is None:
        reasons.append("missing recovery-time metric")
    if config.require_data_loss_check and run.data_loss_detected is None:
        reasons.append("missing data-loss check")
    if run.data_loss_detected is True:
        reasons.append("data loss detected")
    return reasons


def _count_consecutive_greens(runs: list[CaseRun], current_sha: str, config: FlakeBudgetConfig) -> tuple[int, list[str]]:
    streak = 0
    blockers: list[str] = []
    for run in reversed(runs):
        if run.definition_sha256 != current_sha:
            blockers.append("case definition changed; streak reset")
            break
        reasons = _run_satisfies_entry_checks(run, config)
        if reasons:
            blockers.extend(f"{run.run_id}: {reason}" for reason in reasons)
            break
        streak += 1
    return streak, blockers


def _max_consecutive_greens(runs: list[CaseRun], current_sha: str, config: FlakeBudgetConfig) -> int:
    best = current = 0
    for run in runs:
        if run.definition_sha256 != current_sha or _run_satisfies_entry_checks(run, config):
            current = 0
            continue
        current += 1
        best = max(best, current)
    return best


def _build_escalation(case_id: str, reason: str, config: FlakeBudgetConfig) -> dict[str, Any]:
    return {
        "caseId": case_id,
        "action": config.escalation_action,
        "labels": list(config.escalation_labels),
        "title": f"Flake budget breach: {case_id}",
        "reason": reason,
    }


def _classify_case(case_id: str, stats: dict[str, Any], config: FlakeBudgetConfig) -> tuple[str, str, dict[str, Any] | None]:
    if stats["dataLossInWindow"]:
        reason = "data loss detected within the rolling window"
        return "budget_breach", reason, _build_escalation(case_id, reason, config)
    if stats["breached"]:
        reason = (
            f"flake rate {stats['flakeRate']:.2%} exceeds budget "
            f"{config.max_flake_rate:.2%} over {stats['windowCount']} run(s)"
        )
        return "budget_breach", reason, _build_escalation(case_id, reason, config)
    if stats["admitted"] and stats["latestOk"]:
        return "gating", "meets consecutive-green entry rule and flake budget", None
    if stats["admitted"]:
        reason = f"admitted gating case failed latest check: {', '.join(stats['blockers']) or 'non-pass verdict'}"
        return "budget_breach", reason, _build_escalation(case_id, reason, config)
    reason = f"{stats['streak']}/{config.entry_consecutive_greens} qualifying consecutive greens"
    if stats["blockers"]:
        reason = f"{reason} ({'; '.join(stats['blockers'])})"
    return "soak_entry", reason, None


def _evaluate_case(entry: Any, idx: int, config: FlakeBudgetConfig) -> tuple[dict[str, Any], dict[str, Any] | None]:
    path = f"history.cases[{idx}]"
    case = _require_mapping(entry, path)
    case_id = _require_str(case.get("caseId"), f"{path}.caseId")
    current_sha = _require_str(case.get("currentDefinitionSha256"), f"{path}.currentDefinitionSha256")
    prior_gating = _require_bool(case.get("admittedGating", False), f"{path}.admittedGating")
    runs = _parse_case_runs(case.get("runs"), path)
    matching_runs = [run for run in runs if run.definition_sha256 == current_sha]
    window = matching_runs[-config.rolling_window_runs:]
    passes = sum(1 for run in window if not _run_satisfies_entry_checks(run, config))
    failures = len(window) - passes
    pass_rate = passes / len(window) if window else 0.0
    flake_rate = failures / len(window) if window else 0.0
    streak, blockers = _count_consecutive_greens(runs, current_sha, config)
    ever_admitted = _max_consecutive_greens(runs, current_sha, config) >= config.entry_consecutive_greens
    admitted_sha = case.get("admittedDefinitionSha256")
    prior_matches_current = prior_gating and (
        admitted_sha == current_sha
        if isinstance(admitted_sha, str) and admitted_sha.strip()
        else all(run.definition_sha256 == current_sha for run in runs)
    )
    breached = (
        len(window) >= config.min_runs_for_budget
        and Fraction(failures, len(window)) > Fraction(str(config.max_flake_rate))
    )
    stats = {
        "flakeRate": flake_rate,
        "windowCount": len(window),
        "streak": streak,
        "blockers": blockers,
        "latestOk": bool(matching_runs) and not _run_satisfies_entry_checks(matching_runs[-1], config),
        "breached": breached,
        "dataLossInWindow": any(run.data_loss_detected is True for run in window),
        "admitted": streak >= config.entry_consecutive_greens or prior_matches_current or ever_admitted,
    }
    bucket, reason, escalation = _classify_case(case_id, stats, config)
    record = {
        "caseId": case_id,
        "classification": bucket,
        "windowRuns": len(window),
        "passRate": round(pass_rate, 4),
        "flakeRate": round(flake_rate, 4),
        "consecutiveGreens": streak,
        "requiredConsecutiveGreens": config.entry_consecutive_greens,
        "recoveryAndDataLossComplete": all(
            (not config.require_recovery_metric or run.recovery_value is not None)
            and (not config.require_data_loss_check or run.data_loss_detected is False)
            for run in window
        ) if window else False,
        "reason": reason,
    }
    return record, escalation


def evaluate_history(config_data: Any, history_data: Any) -> dict[str, Any]:
    config = load_config(config_data)
    history = _require_mapping(history_data, "history")
    if history.get("schema") != HISTORY_SCHEMA:
        raise FlakeBudgetError(f"history.schema: expected {HISTORY_SCHEMA}")
    raw_cases = history.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise FlakeBudgetError("history.cases: expected nonempty list")
    gating: list[dict[str, Any]] = []
    soak_entry: list[dict[str, Any]] = []
    breaching: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []
    seen_cases: set[str] = set()
    for idx, entry in enumerate(raw_cases):
        record, escalation = _evaluate_case(entry, idx, config)
        if record["caseId"] in seen_cases:
            raise FlakeBudgetError(f"history.cases[{idx}].caseId: duplicate case {record['caseId']}")
        seen_cases.add(record["caseId"])
        if record["classification"] == "gating":
            gating.append(record)
        elif record["classification"] == "soak_entry":
            soak_entry.append(record)
        else:
            breaching.append(record)
        if escalation is not None:
            escalations.append(escalation)
    status = "FAIL" if breaching else "PASS"
    return {
        "schema": REPORT_SCHEMA,
        "status": status,
        "maxFlakeRate": config.max_flake_rate,
        "entryConsecutiveGreens": config.entry_consecutive_greens,
        "gatingCases": gating,
        "soakEntryCases": soak_entry,
        "budgetBreachingCases": breaching,
        "escalations": escalations,
    }


def _format_section(title: str, cases: list[dict[str, Any]]) -> list[str]:
    lines = [f"### {title} ({len(cases)})"]
    if not cases:
        lines.append("- None")
        return lines
    for case in cases:
        lines.append(
            f"- `{case['caseId']}`: pass-rate={case['passRate']:.1%}, "
            f"flake-rate={case['flakeRate']:.1%}, streak={case['consecutiveGreens']}/"
            f"{case['requiredConsecutiveGreens']} — {case['reason']}"
        )
    return lines


def render_summary(report: dict[str, Any]) -> str:
    lines = [f"## Live Failure-Suite Flake Budget: **{report['status']}**", ""]
    lines.extend(_format_section("Gating Cases", report["gatingCases"]))
    lines.append("")
    lines.extend(_format_section("Soak / Entry Cases", report["soakEntryCases"]))
    lines.append("")
    lines.extend(_format_section("Budget-Breaching Cases", report["budgetBreachingCases"]))
    return "\n".join(lines) + "\n"


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--report-out", type=Path)
    parser.add_argument("--summary-out", type=Path)
    args = parser.parse_args(argv)
    try:
        report = evaluate_history(_load_json(args.config), _load_json(args.history))
    except (FlakeBudgetError, OSError, ValueError) as exc:
        print(f"flake-budget FAIL: {exc}", file=sys.stderr)
        return 1
    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    summary = render_summary(report)
    if args.summary_out:
        args.summary_out.parent.mkdir(parents=True, exist_ok=True)
        args.summary_out.write_text(summary, encoding="utf-8")
    print(summary, end="")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
