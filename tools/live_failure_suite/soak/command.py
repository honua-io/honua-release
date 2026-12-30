#!/usr/bin/env python3
"""Plans a soak from its seed, or runs it against the disposable install its own run created."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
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
from live_failure_suite.soak.candidate_runs import (
    TRUNK,
    WORKFLOW,
    Candidate,
    RunSource,
    gh_bytes,
    gh_json,
    read_candidate,
    require_campaign,
)
from live_failure_suite.soak.combined import Excuse, Question, combine_attempts, render_verdict
from live_failure_suite.soak.faults import FAULTS
from live_failure_suite.soak.plan import SoakPlan, SoakRequest, draw_plan
from live_failure_suite.soak.report import EXIT_CODES, SoakRun, render_markdown, with_teardown
from live_failure_suite.soak.runner import SoakRunner, require_disposable_install
from live_failure_suite.suite_runner import describe

# What the four hours of the fault role leave for faults, after the first inbox check, the sweep and the clean-up.
LONGEST_SOAK_MINUTES = 170
# The longest fault has to fit into the first two thirds, which are for faults that come alone.
SHORTEST_SOAK_MINUTES = 120
PLAN_FILE = "soak-plan.json"
PROGRESS_FILE = "soak-progress.json"
VERDICT_FILE = "soak-verdict.json"
NOT_A_VERDICT = "not_a_verdict"


def _planned(args: argparse.Namespace) -> SoakPlan:
    if not SHORTEST_SOAK_MINUTES <= args.minutes <= LONGEST_SOAK_MINUTES:
        raise ValueError(f"a soak lasts from {SHORTEST_SOAK_MINUTES} to {LONGEST_SOAK_MINUTES} minutes")
    validate_stack_name(args.stack_name)
    require_campaign(args.campaign)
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
    summary = {**run_soak(plan, live, args.out / PROGRESS_FILE).summary(), "campaign": args.campaign,
               "runToken": args.run_token, "stackName": args.stack_name, "teardown": None}
    write_outputs((summary, render_markdown(summary)), args.out, args.summary)
    return summary["exitCode"]


def _cmd_combine(args: argparse.Namespace) -> int:
    require_campaign(args.campaign)
    decision = _decision()
    asking = int(decision["runNumber"]) if decision else None
    runs = read_candidate(Candidate(args.server_image, args.commit),
                          RunSource(args.repository, gh_json, gh_bytes, asking))
    question = Question(args.campaign, [Excuse.parse(line) for line in args.rig_faults.splitlines() if line.strip()],
                        [name.strip() for name in args.claims.split(",") if name.strip()])
    verdict = {**combine_attempts(question, runs), "decision": decision,
               "candidate": {"serverImage": args.server_image, "commit": args.commit}}
    if decision is None:
        verdict |= {"overall": NOT_A_VERDICT, "wouldBe": verdict["overall"], "exitCode": EXIT_CODES["incomplete"]}
        print("This is not a verdict: only the workflow on trunk gives one.", file=sys.stderr)
    args.out.mkdir(parents=True, exist_ok=True)
    _write_json(args.out / VERDICT_FILE, verdict)
    print(render_verdict(verdict))
    return verdict["exitCode"]


def _decision() -> dict[str, str] | None:
    """The run that gives the verdict and who asked for it, who also answers for its excuses. None anywhere else."""
    env = os.environ
    if not env.get("GITHUB_WORKFLOW_REF", "").endswith(f"/.github/workflows/{WORKFLOW}@refs/heads/{TRUNK}"):
        return None
    return {"actor": env["GITHUB_ACTOR"], "triggeringActor": env["GITHUB_TRIGGERING_ACTOR"],
            "runId": env["GITHUB_RUN_ID"], "runAttempt": env["GITHUB_RUN_ATTEMPT"],
            "runNumber": env["GITHUB_RUN_NUMBER"], "commit": env["GITHUB_SHA"]}


def _cmd_record_teardown(args: argparse.Namespace) -> int:
    """The install is deleted after the soak has written its summary."""
    summary_file = args.out / "summary.json"
    if not summary_file.exists():
        print("The soak left no summary, so there is nothing to add the deletion to.", file=sys.stderr)
        return 0
    teardown_file = args.out / "teardown.json"
    teardown = json.loads(teardown_file.read_text(encoding="utf-8")) if teardown_file.exists() else None
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    _write_json(summary_file, with_teardown(summary, teardown))
    return 0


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
        command.add_argument("--campaign", required=True, help="The name all parts of one soak share.")
        command.set_defaults(handler=handler)
    teardown = commands.add_parser("record-teardown", help="Add the deletion of the install to the soak's summary.")
    teardown.add_argument("--out", type=Path, required=True)
    teardown.set_defaults(handler=_cmd_record_teardown)
    combine = commands.add_parser("combine", help="Judge every soak run of one candidate together.")
    combine.add_argument("--server-image", required=True)
    combine.add_argument("--commit", required=True, help="The commit of this repository that the soak ran at.")
    combine.add_argument("--campaign", required=True, help="Its parts are to prove the candidate.")
    combine.add_argument("--repository", default="honua-io/honua-release")
    combine.add_argument("--rig-faults", default="", metavar="RUN-ATTEMPT=EVIDENCE",
                         help="One line for each red attempt that a refused AWS call caused.")
    combine.add_argument("--claims", default="", metavar="FAULT,...",
                         help="The faults the verdict is used to prove; it is a fail when no part proved one of them.")
    combine.add_argument("--out", type=Path, required=True)
    combine.set_defaults(handler=_cmd_combine)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except (InjectionGuardError, ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"live-failure-soak error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
