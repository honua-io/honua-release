#!/usr/bin/env python3
"""CLI runner for bounded deterministic parser fuzzing with reproducible crash artifacts."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from security_gate.client import TargetConfig, resolve_featureserver_layer  # noqa: E402
from security_gate.parser_fuzz import (  # noqa: E402
    DEFAULT_BUDGET_S,
    DEFAULT_MAX_CASES_PER_SURFACE,
    DEFAULT_PER_CASE_TIMEOUT_S,
    FuzzConfig,
    FuzzRunResult,
    replay_reproducer,
    run_parser_fuzzing,
)
from security_regression_gate import DEFAULT_BASE_URL, _load_seed_targets  # noqa: E402

SCHEMA_VERSION = "honua.security-parser-fuzz-report/v1"
REPRODUCER_SCHEMA = "honua.security-parser-fuzz-reproducers/v1"
DEFAULT_OUT_PATH = Path("parser-fuzz-report.json")
DEFAULT_REPRODUCERS_PATH = Path("parser-fuzz-reproducers.json")


def _default_seed() -> int:
    return int(datetime.now(timezone.utc).strftime("%Y%m%d"))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bounded deterministic parser fuzzing runner.")
    parser.add_argument("--base-url", default=os.environ.get("E2E_BASE", DEFAULT_BASE_URL))
    parser.add_argument("--admin-key", default=os.environ.get("E2E_API_KEY", ""))
    parser.add_argument("--seed-manifest", type=Path, default=None)
    parser.add_argument("--seed", default="")
    parser.add_argument("--budget-seconds", type=float, default=DEFAULT_BUDGET_S)
    parser.add_argument("--per-case-timeout", type=float, default=DEFAULT_PER_CASE_TIMEOUT_S)
    parser.add_argument("--max-cases-per-surface", type=int, default=DEFAULT_MAX_CASES_PER_SURFACE)
    parser.add_argument("--server-sha", default=os.environ.get("SERVER_SHA", ""))
    parser.add_argument("--server-digest", default=os.environ.get("SERVER_DIGEST", ""))
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_PATH)
    parser.add_argument("--reproducers-out", type=Path, default=DEFAULT_REPRODUCERS_PATH)
    parser.add_argument("--replay", type=Path, default=None)
    return parser.parse_args(argv)


def _resolve_seed(raw: str) -> int:
    cleaned = raw.strip()
    return int(cleaned) if cleaned else _default_seed()


def build_report(candidate: dict[str, str], result: FuzzRunResult) -> dict[str, object]:
    """Assemble the machine-readable parser fuzzing report."""
    total_cases = sum(item.cases_executed for item in result.surfaces)
    failed_count = len(result.failures)
    return {
        "schema": SCHEMA_VERSION,
        "status": "PASS" if failed_count == 0 else "FAIL",
        "generatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "candidate": candidate,
        "seed": result.seed,
        "budgetSeconds": result.budget_s,
        "elapsedSeconds": result.elapsed_s,
        "summary": {
            "surfaces": len(result.surfaces),
            "casesExecuted": total_cases,
            "failed": failed_count,
        },
        "surfaces": [asdict(item) for item in result.surfaces],
    }


def build_reproducer_artifact(candidate: dict[str, str], result: FuzzRunResult) -> dict[str, object]:
    """Assemble reproducible crash/timeout records for artifact upload and local replay."""
    return {
        "schema": REPRODUCER_SCHEMA,
        "generatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "candidate": candidate,
        "seed": result.seed,
        "replayCommand": f"python3 tools/security_parser_fuzz.py --replay parser-fuzz-reproducers.json",
        "reproducers": [asdict(item) for item in result.failures],
    }


def render_markdown(report: dict[str, object]) -> str:
    """Render a concise Markdown summary for stdout and GitHub step summaries."""
    summary = report["summary"]
    lines = [
        f"## Parser Fuzzing: {report['status']}",
        "",
        f"- Seed: `{report['seed']}` (budget `{report['budgetSeconds']}s`, elapsed `{report['elapsedSeconds']}s`)",
        f"- Cases executed: {summary['casesExecuted']} across {summary['surfaces']} surfaces ({summary['failed']} failed)",
        "",
        "| Surface | Cases | Passed | Failed | Max Latency (ms) | Post-Readiness |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in report["surfaces"]:
        ready = "PASS" if row["readiness_ok"] else "FAIL"
        lines.append(
            f"| `{row['surface']}` | {row['cases_executed']} | {row['passed']} "
            f"| {row['failed']} | {row['max_elapsed_ms']} | {ready} |"
        )
    return "\n".join(lines) + "\n"


def _write_artifacts(
    out_path: Path, reproducers_path: Path, payloads: tuple[dict[str, object], dict[str, object], str]
) -> None:
    report, reproducers, markdown = payloads
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    out_path.with_suffix(".md").write_text(markdown, encoding="utf-8")
    reproducers_path.parent.mkdir(parents=True, exist_ok=True)
    reproducers_path.write_text(json.dumps(reproducers, indent=2) + "\n", encoding="utf-8")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with Path(step_summary).open("a", encoding="utf-8") as handle:
            handle.write(markdown)


def _run_replay(target: TargetConfig, replay_path: Path, timeout_s: float) -> int:
    doc = json.loads(replay_path.read_text(encoding="utf-8"))
    entries = doc.get("reproducers") or []
    failures = [item for entry in entries if (item := replay_reproducer(target, entry, timeout_s)) is not None]
    print(json.dumps({"replayed": len(entries), "failed": len(failures)}, indent=2))
    return 0 if not failures else 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    service_name, layer_id, write_layer_id = _load_seed_targets(args.seed_manifest)
    secrets = (args.admin_key,) if args.admin_key else ()
    target = TargetConfig(
        base_url=args.base_url,
        sink_url="",
        admin_key=args.admin_key,
        secrets=secrets,
        service_name=service_name,
        layer_id=layer_id,
        write_layer_id=write_layer_id,
    )
    target = resolve_featureserver_layer(target)
    if args.replay is not None:
        return _run_replay(target, args.replay, args.per_case_timeout)
    config = FuzzConfig(
        seed=_resolve_seed(args.seed),
        budget_s=args.budget_seconds,
        per_case_timeout_s=args.per_case_timeout,
        max_cases_per_surface=args.max_cases_per_surface,
    )
    candidate = {"serverSha": args.server_sha, "serverDigest": args.server_digest}
    result = run_parser_fuzzing(target, config)
    report = build_report(candidate, result)
    reproducers = build_reproducer_artifact(candidate, result)
    markdown = render_markdown(report)
    _write_artifacts(args.out, args.reproducers_out, (report, reproducers, markdown))
    print(markdown)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
