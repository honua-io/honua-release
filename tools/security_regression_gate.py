#!/usr/bin/env python3
"""Run candidate-bound HTTP defensive-controls regression checks and emit a report."""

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

from security_gate.checks_boundary import (  # noqa: E402
    run_auth_checks,
    run_outbound_url_checks,
    run_parser_bound_checks,
    run_resource_limit_checks,
)
from security_gate.client import (  # noqa: E402
    DEFAULT_MAX_PAGE_SIZE,
    CheckOutcome,
    TargetConfig,
    check_readiness,
)

SCHEMA_VERSION = "honua.security-regression-report/v1"
DEFAULT_BASE_URL = "http://localhost:8080"
DEFAULT_SINK_URL = "http://127.0.0.1:18089"
DEFAULT_OUT_PATH = Path("security-regression-report.json")
CHECK_GROUPS = (
    ("outbound-url", run_outbound_url_checks),
    ("parser-bounds", run_parser_bound_checks),
    ("auth-boundary", run_auth_checks),
    ("resource-limits", run_resource_limit_checks),
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Candidate-bound HTTP defensive-controls regression gate.")
    parser.add_argument("--base-url", default=os.environ.get("E2E_BASE", DEFAULT_BASE_URL))
    parser.add_argument("--https-base-url", default=os.environ.get("E2E_HTTPS_BASE", ""))
    parser.add_argument("--cafile", default=os.environ.get("E2E_TLS_CAFILE", ""))
    parser.add_argument("--sink-url", default=os.environ.get("E2E_SINK_URL", DEFAULT_SINK_URL))
    parser.add_argument("--admin-key", default=os.environ.get("E2E_API_KEY", ""))
    parser.add_argument("--seed-manifest", type=Path, default=None)
    parser.add_argument("--max-page-size", type=int, default=DEFAULT_MAX_PAGE_SIZE)
    parser.add_argument("--server-sha", default=os.environ.get("SERVER_SHA", ""))
    parser.add_argument("--server-digest", default=os.environ.get("SERVER_DIGEST", ""))
    parser.add_argument("--lock-digest", default=os.environ.get("LOCK_DIGEST", ""))
    parser.add_argument("--architecture", default=os.environ.get("SECURITY_GATE_ARCH", "arm64"))
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_PATH)
    parser.add_argument("--receipt-out", type=Path, default=None)
    return parser.parse_args(argv)


def _load_seed_targets(seed_manifest: Path | None) -> tuple[str, str, str, str]:
    """Service, read layer handle, write layer handle and the read layer's FeatureServer index."""
    if seed_manifest is None:
        return "maui-zoning", "2", "7", ""
    data = json.loads(seed_manifest.read_text(encoding="utf-8"))
    service = str(data.get("service") or "maui-zoning")
    layers = data.get("layers") or {}
    layer_id = str(layers.get("maui_zoning") or "2")
    demo = data.get("demo") or {}
    write_entry = demo.get("maui-inspections") or {}
    write_layer_id = str(write_entry.get("layerId") or layer_id)
    feature_layer = (data.get("featureServerLayers") or {}).get(service)
    feature_layer_id = "" if feature_layer is None else str(feature_layer)
    return service, layer_id, write_layer_id, feature_layer_id


def _group_readiness(target: TargetConfig, group_name: str) -> CheckOutcome:
    outcome = check_readiness(target)
    return CheckOutcome(
        group="readiness",
        name=f"readiness-after-{group_name}",
        passed=outcome.passed,
        detail=outcome.detail,
        status=outcome.status,
        elapsed_ms=outcome.elapsed_ms,
    )


def run_all_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Execute all four defensive-control groups with a readiness check after each."""
    outcomes: list[CheckOutcome] = []
    for group_name, runner in CHECK_GROUPS:
        outcomes.extend(runner(target))
        outcomes.append(_group_readiness(target, group_name))
    return outcomes


def _summarize_groups(outcomes: list[CheckOutcome]) -> dict[str, dict[str, object]]:
    groups: dict[str, dict[str, object]] = {}
    for outcome in outcomes:
        entry = groups.setdefault(outcome.group, {"passed": 0, "failed": 0, "status": "PASS"})
        key = "passed" if outcome.passed else "failed"
        entry[key] = int(entry[key]) + 1
        if not outcome.passed:
            entry["status"] = "FAIL"
    return groups


def build_report(candidate: dict[str, str], outcomes: list[CheckOutcome]) -> dict[str, object]:
    """Assemble the machine-readable security regression gate report."""
    passed_count = sum(1 for item in outcomes if item.passed)
    failed_count = len(outcomes) - passed_count
    return {
        "schema": SCHEMA_VERSION,
        "status": "PASS" if failed_count == 0 else "FAIL",
        "generatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "candidate": candidate,
        "summary": {
            "total": len(outcomes),
            "passed": passed_count,
            "failed": failed_count,
        },
        "groups": _summarize_groups(outcomes),
        "outcomes": [asdict(item) for item in outcomes],
    }


def render_markdown(report: dict[str, object]) -> str:
    """Render a concise Markdown summary suitable for stdout and GitHub step summaries."""
    candidate = report["candidate"]
    summary = report["summary"]
    lines = [
        f"## Security Regression Gate: {report['status']}",
        "",
        f"- Server SHA: `{candidate.get('serverSha') or 'unspecified'}`",
        f"- Server Digest: `{candidate.get('serverDigest') or 'unspecified'}`",
        f"- Platform Lock Digest: `{candidate.get('platformLockDigest') or 'unspecified'}`",
        f"- Checks: {summary['passed']}/{summary['total']} passed ({summary['failed']} failed)",
        "",
        "| Group | Check | Result | Detail |",
        "| --- | --- | --- | --- |",
    ]
    for item in report["outcomes"]:
        verdict = "PASS" if item["passed"] else "FAIL"
        detail = str(item["detail"]).replace("|", "/")
        lines.append(f"| {item['group']} | `{item['name']}` | {verdict} | {detail} |")
    return "\n".join(lines) + "\n"


def build_promise_receipt(report: dict[str, object], architecture: str) -> dict[str, object] | None:
    """Emit a candidate-bound release-promise receipt only when every check passes."""
    candidate = report.get("candidate") or {}
    if not isinstance(candidate, dict):
        return None
    sha = str(candidate.get("serverSha") or "")
    digest = str(candidate.get("serverDigest") or "")
    lock = str(candidate.get("platformLockDigest") or "")
    if report.get("status") != "PASS" or not (sha and digest and lock):
        return None
    return {
        "schema": "honua.release-promise-receipt/v1",
        "row": "security-regression",
        "status": "PASS",
        "serverSha": sha,
        "imageDigest": digest,
        "platformLockDigest": lock,
        "observedAt": report["generatedAt"],
        "assertions": {
            "live": True,
            "architecture": architecture,
        },
    }


def _write_outputs(out_path: Path, report: dict[str, object], markdown: str) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    out_path.with_suffix(".md").write_text(markdown, encoding="utf-8")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with Path(step_summary).open("a", encoding="utf-8") as handle:
            handle.write(markdown)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    service_name, layer_id, write_layer_id, feature_layer_id = _load_seed_targets(args.seed_manifest)
    secrets = (args.admin_key,) if args.admin_key else ()
    target = TargetConfig(
        base_url=args.base_url,
        sink_url=args.sink_url,
        admin_key=args.admin_key,
        secrets=secrets,
        https_base_url=args.https_base_url,
        cafile=args.cafile or None,
        service_name=service_name,
        layer_id=layer_id,
        write_layer_id=write_layer_id,
        feature_layer_id=feature_layer_id,
        max_page_size=args.max_page_size,
    )
    candidate = {
        "serverSha": args.server_sha,
        "serverDigest": args.server_digest,
        "platformLockDigest": args.lock_digest,
    }
    outcomes = run_all_checks(target)
    report = build_report(candidate, outcomes)
    markdown = render_markdown(report)
    _write_outputs(args.out, report, markdown)
    if args.receipt_out is not None:
        receipt = build_promise_receipt(report, args.architecture)
        if receipt is not None:
            args.receipt_out.parent.mkdir(parents=True, exist_ok=True)
            args.receipt_out.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(markdown)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
