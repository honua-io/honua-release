#!/usr/bin/env python3
"""CLI for listing, planning, evaluating, and executing the live failure suite."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from live_failure_suite.assertions import load_observations_file, redact_value, require_current_run
from live_failure_suite.cases import CASE_SETS, resolve_cases
from live_failure_suite.evaluator import evaluate_suite, render_summary_markdown
from live_failure_suite.injectors import (
    InjectionGuardError,
    TargetContext,
    validate_bake_window_minutes,
    validate_case_variant,
    validate_stack_name,
    verify_target_before_injection,
)
from live_failure_suite.models import (
    DEFAULT_BAKE_WINDOW_MINUTES,
    DEFAULT_DEPLOYMENT_STRATEGY,
    DEFAULT_REGION,
    LIFECYCLE_EPHEMERAL_TAG_VALUE,
    MONTHLY_BUDGET_LIMIT_USD,
    CaseSpec,
    StackVariant,
)

TOOLS_DIR = Path(__file__).resolve().parents[1]


def _write_outputs(summary_data: tuple[dict, str], out_dir: Path, summary_path: Path | None) -> None:
    summary, markdown = summary_data
    redacted_markdown = str(redact_value(markdown))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(
        json.dumps(redact_value(summary), indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "summary.md").write_text(redacted_markdown, encoding="utf-8")
    if summary_path is not None:
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        with summary_path.open("a", encoding="utf-8") as stream:
            stream.write(redacted_markdown)


def _plan_payload(cases: Sequence[CaseSpec], args: argparse.Namespace) -> dict:
    return {
        "schema": "honua.live-failure-plan/v1",
        "stackName": args.stack_name,
        "stackVariant": args.stack_variant,
        "lifecycleMode": LIFECYCLE_EPHEMERAL_TAG_VALUE,
        "deploymentStrategy": DEFAULT_DEPLOYMENT_STRATEGY,
        "bakeWindowMinutes": args.bake_window_minutes,
        "monthlyBudgetLimitUsd": MONTHLY_BUDGET_LIMIT_USD,
        "caseSet": args.case_set,
        "plannedCount": len(cases),
        "cases": [
            {
                "caseId": spec.case_id,
                "kind": spec.kind.value,
                "expectation": spec.expectation.value,
                "requiredStackVariant": (
                    spec.required_stack_variant.value if spec.required_stack_variant else None
                ),
                "actionId": spec.injection.action_id,
                "maxRecoverySeconds": spec.pass_rule.max_recovery_seconds,
                "requiredAssertions": list(spec.pass_rule.required_assertions()),
            }
            for spec in cases
        ],
    }


def _cmd_list(args: argparse.Namespace) -> int:
    cases = resolve_cases(args.case_set, args.cases)
    payload = {
        "caseSets": {name: list(ids) for name, ids in CASE_SETS.items()},
        "selected": [spec.case_id for spec in cases],
    }
    print(json.dumps(payload, indent=2))
    return 0


def _validate_target_plan(cases: Sequence[CaseSpec], args: argparse.Namespace) -> StackVariant:
    validate_stack_name(args.stack_name)
    validate_bake_window_minutes(args.bake_window_minutes)
    variant = StackVariant(args.stack_variant)
    for spec in cases:
        validate_case_variant(spec, variant)
    return variant


def _cmd_plan(args: argparse.Namespace) -> int:
    cases = resolve_cases(args.case_set, args.cases)
    if not cases:
        print("Zero cases planned; failing closed.", file=sys.stderr)
        return 1
    _validate_target_plan(cases, args)
    payload = _plan_payload(cases, args)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "plan.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Planned {len(cases)} case(s) for {args.stack_name} ({args.stack_variant}).")
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    cases = resolve_cases(args.case_set, args.cases)
    observations = load_observations_file(args.observations)
    require_current_run(observations, args.stack_name, args.run_started_at)
    summary = evaluate_suite(cases, observations)
    markdown = render_summary_markdown(summary)
    _write_outputs((summary.to_dict(), markdown), args.out, args.summary)
    if summary.exit_code != 0:
        print(f"Live failure suite failed: {'; '.join(summary.reasons)}", file=sys.stderr)
    return summary.exit_code


def _cmd_run(args: argparse.Namespace) -> int:
    cases = resolve_cases(args.case_set, args.cases)
    if not cases:
        print("Zero cases planned; failing closed.", file=sys.stderr)
        return 1
    variant = _validate_target_plan(cases, args)
    if not args.execute:
        print("Refusing live execution without --execute; failing closed.", file=sys.stderr)
        return 1
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    from launch_stack_aws import AwsJsonTransport

    aws = AwsJsonTransport(args.region)
    context = TargetContext(
        stack_name=args.stack_name,
        region=args.region,
        stack_variant=variant,
        fis_template_prefix=args.fis_template_prefix,
        good_image_uri=args.good_image_uri,
        bad_image_uri=args.bad_image_uri,
    )
    for spec in cases:
        verify_target_before_injection(aws, spec, context)
    summary = evaluate_suite(cases, {})
    _write_outputs((summary.to_dict(), render_summary_markdown(summary)), args.out, args.summary)
    print(
        "Live case runner is not yet wired to execute injections against live stacks; failing closed.",
        file=sys.stderr,
    )
    return 1


def _add_selection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--case-set", choices=(*CASE_SETS.keys(), "custom"), default="all")
    parser.add_argument("--cases", default="", help="Comma-separated case ids when --case-set=custom")


def _add_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--stack-name", required=True)
    parser.add_argument(
        "--stack-variant",
        choices=(StackVariant.STANDARD.value, StackVariant.HIGH_AVAILABILITY.value),
        default=StackVariant.STANDARD.value,
    )
    parser.add_argument(
        "--bake-window-minutes",
        type=int,
        default=DEFAULT_BAKE_WINDOW_MINUTES,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    list_cmd = sub.add_parser("list", help="List available case sets and case ids.")
    _add_selection_args(list_cmd)
    list_cmd.set_defaults(handler=_cmd_list)

    plan_cmd = sub.add_parser("plan", help="Validate stack scope and emit an execution plan.")
    _add_target_args(plan_cmd)
    _add_selection_args(plan_cmd)
    plan_cmd.add_argument("--out", type=Path, required=True)
    plan_cmd.set_defaults(handler=_cmd_plan)

    eval_cmd = sub.add_parser("evaluate", help="Evaluate recorded observations fail-closed.")
    _add_selection_args(eval_cmd)
    eval_cmd.add_argument("--observations", type=Path, required=True)
    eval_cmd.add_argument("--stack-name", required=True)
    eval_cmd.add_argument("--run-started-at", required=True, help="UTC time this run began.")
    eval_cmd.add_argument("--out", type=Path, required=True)
    eval_cmd.add_argument("--summary", type=Path)
    eval_cmd.set_defaults(handler=_cmd_evaluate)

    run_cmd = sub.add_parser("run", help="Run a selected case set against a live ephemeral gate stack.")
    _add_target_args(run_cmd)
    _add_selection_args(run_cmd)
    run_cmd.add_argument("--region", default=DEFAULT_REGION)
    run_cmd.add_argument("--fis-template-prefix", default="")
    run_cmd.add_argument("--good-image-uri", default="")
    run_cmd.add_argument("--bad-image-uri", default="")
    run_cmd.add_argument("--out", type=Path, required=True)
    run_cmd.add_argument("--summary", type=Path)
    run_cmd.add_argument("--execute", action="store_true")
    run_cmd.set_defaults(handler=_cmd_run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (InjectionGuardError, ValueError, OSError, json.JSONDecodeError) as error:
        print(f"live-failure-suite error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
