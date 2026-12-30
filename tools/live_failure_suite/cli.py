#!/usr/bin/env python3
"""CLI for listing, planning, evaluating, and executing the live failure suite."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from typing import Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gate_stack_evidence import AnswerLog, recording
from live_failure_suite.assertions import load_observations_file, redact_value, require_current_run
from live_failure_suite.cases import CASE_SETS, resolve_cases
from live_failure_suite.cause_catalogue import issues_behind
from live_failure_suite.cause_evidence import EvidenceSettings
from live_failure_suite.evaluator import evaluate_suite, render_summary_markdown
from live_failure_suite.injectors import (
    InjectionGuardError,
    TargetContext,
    validate_case_images,
    validate_case_variant,
    validate_stack_name,
)
from live_failure_suite.installer_update import InstallerUpdateScript
from live_failure_suite.issue_states import load_issue_states, read_issue_states, write_issue_states
from live_failure_suite.live import LiveInputs, run_live
from live_failure_suite.models import (
    DEFAULT_DEPLOYMENT_STRATEGY,
    DEFAULT_REGION,
    LIFECYCLE_EPHEMERAL_TAG_VALUE,
    MONTHLY_BUDGET_LIMIT_USD,
    CaseSpec,
    StackVariant,
)
from live_failure_suite.service_api import http_sender
from live_failure_suite.suite_runner import SuiteRun, describe

API_KEY_VARIABLE = "HONUA_GATE_STACK_KEY"
AWS_CALL_TIMEOUT_SECONDS = 60
DEFAULT_RUN_MINUTES = 200
SIGN_IN_ANSWERS = "sign-in-answers.json"
SERVICE_ANSWERS = "service-answers.json"
CALLBACK_SYNC = "sign-in-callback.json"


def write_outputs(summary_data: tuple[dict, str], out_dir: Path, summary_path: Path | None) -> None:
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


def _validate_target_plan(cases: Sequence[CaseSpec], args: argparse.Namespace) -> None:
    validate_stack_name(args.stack_name)
    variant = StackVariant(args.stack_variant)
    for spec in cases:
        validate_case_variant(spec, variant)
        validate_case_images(spec, args.good_image_uri, args.bad_image_uri)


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


def issues_behind_cases(cases: Sequence[CaseSpec]) -> tuple[str, ...]:
    return issues_behind([spec.case_id for spec in cases])


def _cmd_read_issue_states(args: argparse.Namespace) -> int:
    cases = resolve_cases(args.case_set, args.cases)
    write_issue_states(read_issue_states(issues_behind_cases(cases), http_sender()), args.out)
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    cases = resolve_cases(args.case_set, args.cases)
    observations = load_observations_file(args.observations)
    require_current_run(observations, args.stack_name, args.run_started_at)
    summary = evaluate_suite(cases, observations)
    markdown = render_summary_markdown(summary)
    write_outputs((summary.to_dict(), markdown), args.out, args.summary)
    if summary.exit_code != 0:
        print(f"Live failure suite failed: {'; '.join(summary.reasons)}", file=sys.stderr)
    return summary.exit_code


def target_context(args: argparse.Namespace) -> TargetContext:
    return TargetContext(
        stack_name=args.stack_name,
        region=args.region,
        stack_variant=StackVariant(args.stack_variant),
        good_image_uri=args.good_image_uri,
        bad_image_uri=args.bad_image_uri,
        client_token=args.run_token,
    )


def live_inputs(args: argparse.Namespace, answers: AnswerLog, issues: Sequence[str]) -> LiveInputs:
    from launch_stack_aws import AwsJsonTransport

    return LiveInputs(
        aws=AwsJsonTransport(args.region, AWS_CALL_TIMEOUT_SECONDS),
        send=recording(http_sender(), answers),
        api_key=os.environ.get(API_KEY_VARIABLE, ""),
        minutes=args.max_minutes,
        evidence=EvidenceSettings(load_issue_states(args.out, issues), args.out),
        installer_update=InstallerUpdateScript(args.harness, args.region, _installed(args.install_journal)["templateUrl"]),
    )


def _cmd_run(args: argparse.Namespace) -> int:
    cases = resolve_cases(args.case_set, args.cases)
    if not cases:
        print("Zero cases planned; failing closed.", file=sys.stderr)
        return 1
    _validate_target_plan(cases, args)
    if not args.execute:
        print("Refusing live execution without --execute; failing closed.", file=sys.stderr)
        return 1
    answers = AnswerLog(args.out / SERVICE_ANSWERS)
    context = replace(target_context(args), fault_agent=_installed(args.install_journal).get("faultAgent"))
    run = _run_or_report(cases, context, live_inputs(args, answers, issues_behind_cases(cases)))
    summary = evaluate_suite(cases, run.observations, run.problems)
    subject = {"stackName": args.stack_name, "stackVariant": args.stack_variant,
               "goodImage": args.good_image_uri, "badImage": args.bad_image_uri}
    refusals = {"signIn": recorded_before(args.out, SIGN_IN_ANSWERS),
                "serviceTotal": answers.total, "serviceFile": SERVICE_ANSWERS}
    report = {**summary.to_dict(), "subject": subject, "refusedAnswers": refusals,
              "signInCallback": recorded_before(args.out, CALLBACK_SYNC),
              "refusedServerActions": run.refused_actions,
              "opsInbox": {"atRest": run.inbox_at_rest, "outsideCases": run.inbox_outside_cases}}
    write_outputs((report, render_summary_markdown(summary)), args.out, args.summary)
    if summary.exit_code != 0:
        print(f"Live failure suite failed: {redact_value('; '.join(summary.reasons))}", file=sys.stderr)
    return summary.exit_code


def _installed(journal: Path) -> dict:
    """What create-install recorded about the test stack, such as where it published the template."""
    return json.loads(journal.read_text(encoding="utf-8"))["install"]


def recorded_before(out_dir: Path, name: str) -> dict | None:
    """What an earlier step of the job recorded; none when another caller prepared the install."""
    kept = out_dir / name
    return json.loads(kept.read_text(encoding="utf-8")) if kept.exists() else None


def _run_or_report(cases: Sequence[CaseSpec], context: TargetContext, inputs: LiveInputs) -> SuiteRun:
    """A run that breaks before its first case still writes a report, and the report is red."""
    try:
        return run_live(cases, context, inputs)
    except Exception as error:  # noqa: BLE001
        return SuiteRun(problems=[describe(error)])


def _add_selection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--case-set", choices=(*CASE_SETS.keys(), "custom"), default="all")
    parser.add_argument("--cases", default="", help="Comma-separated case ids when --case-set=custom")


def add_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--stack-name", required=True)
    parser.add_argument(
        "--stack-variant",
        choices=(StackVariant.STANDARD.value, StackVariant.HIGH_AVAILABILITY.value),
        default=StackVariant.STANDARD.value,
    )
    parser.add_argument("--good-image-uri", default="")
    parser.add_argument("--bad-image-uri", default="")


def add_live_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--region", default=DEFAULT_REGION)
    parser.add_argument("--run-token", required=True, help="Short unique token for names this run creates.")
    parser.add_argument("--harness", type=Path, required=True, help="Installer checkout with the update script.")
    parser.add_argument("--install-journal", type=Path, required=True, help="The stacks.json create-install wrote.")
    parser.add_argument("--max-minutes", type=float, default=DEFAULT_RUN_MINUTES)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--summary", type=Path)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    list_cmd = sub.add_parser("list", help="List available case sets and case ids.")
    _add_selection_args(list_cmd)
    list_cmd.set_defaults(handler=_cmd_list)

    plan_cmd = sub.add_parser("plan", help="Validate stack scope and emit an execution plan.")
    add_target_args(plan_cmd)
    _add_selection_args(plan_cmd)
    plan_cmd.add_argument("--out", type=Path, required=True)
    plan_cmd.set_defaults(handler=_cmd_plan)

    states_cmd = sub.add_parser("read-issue-states", help="Record which issues behind missing evidence are open.")
    _add_selection_args(states_cmd)
    states_cmd.add_argument("--out", type=Path, required=True)
    states_cmd.set_defaults(handler=_cmd_read_issue_states)

    eval_cmd = sub.add_parser("evaluate", help="Evaluate recorded observations fail-closed.")
    _add_selection_args(eval_cmd)
    eval_cmd.add_argument("--observations", type=Path, required=True)
    eval_cmd.add_argument("--stack-name", required=True)
    eval_cmd.add_argument("--run-started-at", required=True, help="UTC time this run began.")
    eval_cmd.add_argument("--out", type=Path, required=True)
    eval_cmd.add_argument("--summary", type=Path)
    eval_cmd.set_defaults(handler=_cmd_evaluate)

    run_cmd = sub.add_parser("run", help="Run a selected case set against a live ephemeral gate stack.")
    add_target_args(run_cmd)
    _add_selection_args(run_cmd)
    add_live_args(run_cmd)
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
