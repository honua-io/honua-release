#!/usr/bin/env python3
"""Plans a soak from its seed, or runs it against the disposable install its own run created."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from gate_stack_evidence import AnswerLog
from live_failure_suite.assertions import redact_value
from live_failure_suite.cause_catalogue import CAUSE_EVIDENCE, issues_behind
from live_failure_suite.cli import (
    SERVICE_ANSWERS,
    add_live_args,
    add_target_args,
    live_inputs,
    target_context,
    write_outputs,
)
from live_failure_suite.injectors import InjectionGuardError, TargetContext, validate_case_images, validate_stack_name
from live_failure_suite.issue_states import read_issue_states, write_issue_states
from live_failure_suite.live import LiveInputs, connect
from live_failure_suite.models import StackVariant
from live_failure_suite.service_api import http_sender
from live_failure_suite.soak.combined import combine_parts
from live_failure_suite.soak.faults import FAULTS
from live_failure_suite.soak.plan import SoakPlan, SoakRequest, draw_plan
from live_failure_suite.soak.report import SoakRun, render_markdown
from live_failure_suite.soak.runner import SoakRunner, require_disposable_install
from live_failure_suite.suite_runner import describe

# What the four hours of the fault role leave for faults, after the first inbox check, the sweep and the clean-up.
LONGEST_SOAK_MINUTES = 170
# The longest fault has to fit into the first two thirds, which are for faults that come alone.
SHORTEST_SOAK_MINUTES = 120
PLAN_FILE = "soak-plan.json"
PROGRESS_FILE = "soak-progress.json"


def _planned(args: argparse.Namespace) -> SoakPlan:
    if not SHORTEST_SOAK_MINUTES <= args.minutes <= LONGEST_SOAK_MINUTES:
        raise ValueError(f"a soak lasts from {SHORTEST_SOAK_MINUTES} to {LONGEST_SOAK_MINUTES} minutes")
    validate_stack_name(args.stack_name)
    request = SoakRequest(args.seed, args.minutes, StackVariant(args.stack_variant), args.part)
    plan = replace(draw_plan(request), commit=os.environ.get("GITHUB_SHA", ""))
    for item in plan.injections:
        validate_case_images(item.fault.spec, args.good_image_uri, args.bad_image_uri)
    args.out.mkdir(parents=True, exist_ok=True)
    _write_json(args.out / PLAN_FILE, plan.to_dict())
    return plan


def _write_json(path: Path, content: dict[str, Any]) -> None:
    path.write_text(json.dumps(redact_value(content), indent=2) + "\n", encoding="utf-8")


def _evidence_issues() -> tuple[str, ...]:
    return issues_behind([fault_id for fault_id in FAULTS if fault_id in CAUSE_EVIDENCE])


def _cmd_plan(args: argparse.Namespace) -> int:
    plan = _planned(args)
    write_issue_states(read_issue_states(_evidence_issues(), http_sender()), args.out)
    print(f"Seed {args.seed}, part {args.part} of {plan.parts}: " + ", ".join(
        item.fault.fault_id + (" and a stopped task" if item.overlapping else "") for item in plan.injections))
    return 0


def run_soak(plan: SoakPlan, live: tuple[TargetContext, LiveInputs], progress: Path) -> SoakRun:
    """A soak that cannot even start still reports, and its report is red."""
    context, inputs = live
    try:
        harness = connect([item.fault.spec for item in plan.injections], context, inputs)
        require_disposable_install(harness.aws, harness.stack.installation, context)
        return SoakRunner(harness, context, lambda line: print(line, flush=True)).soak(
            plan, lambda run: _write_json(progress, run.summary()))
    except Exception as error:  # noqa: BLE001
        return SoakRun(plan, problems=[describe(error)])


def _cmd_run(args: argparse.Namespace) -> int:
    plan = _planned(args)
    if not args.execute:
        print("Refusing live execution without --execute; failing closed.", file=sys.stderr)
        return 1
    answers = AnswerLog(args.out / SERVICE_ANSWERS)
    live = target_context(args), live_inputs(args, answers, _evidence_issues())
    summary = run_soak(plan, live, args.out / PROGRESS_FILE).summary()
    write_outputs((summary, render_markdown(summary)), args.out, args.summary)
    return summary["exitCode"]


def _cmd_combine(args: argparse.Namespace) -> int:
    combined = combine_parts([json.loads(path.read_text(encoding="utf-8")) for path in args.summaries], args.claim)
    print(json.dumps(combined, indent=2))
    return combined["exitCode"]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="Draw and record the soak without touching AWS.")
    plan.add_argument("--out", type=Path, required=True)
    run = commands.add_parser("run", help="Run the soak its seed draws.")
    add_live_args(run)
    run.add_argument("--execute", action="store_true")
    for command, handler in ((plan, _cmd_plan), (run, _cmd_run)):
        add_target_args(command)
        command.add_argument("--seed", type=int, required=True)
        command.add_argument("--minutes", type=float, required=True)
        command.add_argument("--part", type=int, default=1)
        command.set_defaults(handler=handler)
    combine = commands.add_parser("combine", help="Judge the parts of one soak together.")
    combine.add_argument("summaries", type=Path, nargs="+")
    combine.add_argument("--claim", action="append", default=[], metavar="FAULT",
                         help="A fault the verdict is used to prove; the soak fails when no part proved it.")
    combine.set_defaults(handler=_cmd_combine)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except (InjectionGuardError, ValueError, OSError) as error:
        print(f"live-failure-soak error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
