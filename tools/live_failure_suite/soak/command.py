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
from live_failure_suite.aws_calls import REFUSAL_FILE, RefusedCall
from live_failure_suite.cases import resolve_cases
from live_failure_suite.cause_catalogue import CAUSE_EVIDENCE, issues_behind
from live_failure_suite.cli import (
    CALLBACK_SYNC,
    SERVICE_ANSWERS,
    add_live_args,
    add_target_args,
    live_inputs,
    recorded_before,
    target_context,
    write_outputs,
)
from live_failure_suite.injectors import (
    InjectionGuardError,
    TargetContext,
    validate_case_images,
    validate_case_variant,
    validate_stack_name,
)
from live_failure_suite.issue_states import read_issue_states, write_issue_states
from live_failure_suite.live import LiveInputs, connect
from live_failure_suite.models import StackVariant
from live_failure_suite.service_api import http_sender
from live_failure_suite.soak.candidate_runs import (
    TRUNK,
    WORKFLOW,
    EXPERIMENTS_STEP,
    INSTALL_STEP,
    RunSource,
    gh_bytes,
    gh_json,
    install_id,
    read_image_runs,
    read_server_image,
)
from live_failure_suite.soak.combined import ImageVerdict, Question, parse_grounds
from live_failure_suite.soak.dry_run import PLAN_FILE, plan_reader, problems_of_dry_run
from live_failure_suite.soak.faults import FAULTS
from live_failure_suite.soak.plan import SoakPlan, SoakRequest, draw_plan
from live_failure_suite.soak.report import EXIT_CODES, SoakRun, render_markdown, with_teardown
from live_failure_suite.soak.runner import SoakRunner, require_disposable_install
from live_failure_suite.soak.soak_code import digest_of_code
from live_failure_suite.soak.verdict_page import render_verdict
from live_failure_suite.suite_runner import describe

# What the four hours of the fault role leave for faults, after the first inbox check, the sweep and the clean-up.
LONGEST_SOAK_MINUTES = 170
# The longest fault has to fit into the first two thirds, which are for faults that come alone.
SHORTEST_SOAK_MINUTES = 120
# A region allows five trails, which nobody can raise; the account keeps one and each install creates one.
MOST_PARTS_SIDE_BY_SIDE = 4
# Between the cases of one install and those of the next.
NEXT_INSTALL = ";"
STEPS_OF_STACKS = {"create-install": INSTALL_STEP, "create-experiments": EXPERIMENTS_STEP}
PROGRESS_FILE = "soak-progress.json"
VERDICT_FILE = "soak-verdict.json"
NOT_A_VERDICT = "not_a_verdict"
DRY_RUN_WORKED = "Every part planned its soak and stopped before AWS. This proves nothing about the server."


def _cmd_matrix(args: argparse.Namespace) -> int:
    """One job for each part of the soak or each group of cases. A run with one install is one job, which is no part."""
    if args.case_set == "soak":
        parts = _parts_of(args)
        entries = [{"part": part, "install": install_id(args.run_id, part)} for part in range(1, parts + 1)]
    else:
        entries = _entries_of_the_suite(args)
    outputs = {"entries": json.dumps(entries), "parts": len(entries)}
    if args.case_set == "soak":
        image = read_server_image(args.server_image)
        outputs |= {"digest": image.digest, "source": image.source}
    print("\n".join(f"{name}={value}" for name, value in outputs.items()))
    return 0


def _entries_of_the_suite(args: argparse.Namespace) -> list[dict[str, Any]]:
    groups = args.cases.split(NEXT_INSTALL)
    if len(groups) == 1:
        return [{"part": 0, "install": args.run_id, "cases": args.cases}]
    if args.case_set != "custom":
        raise ValueError("only custom cases run side by side")
    _require_cases_that_can_run(groups, args)
    _require_parallel(args.parallel)
    return [{"part": part, "install": install_id(args.run_id, part), "cases": group}
            for part, group in enumerate(groups, 1)]


def _require_cases_that_can_run(groups: Sequence[str], args: argparse.Namespace) -> None:
    """Before any install exists: a group refused in its own job would leave the others running for hours."""
    specs = [spec for group in groups for spec in resolve_cases("custom", group)]
    for spec in specs:
        validate_case_variant(spec, StackVariant(args.stack_variant))
        validate_case_images(spec, args.good_image_uri, args.bad_image_uri)
    names = [spec.case_id for spec in specs]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(f"a case runs on one install only: {', '.join(repeated)}")


def _require_parallel(parallel: str) -> None:
    if not (parallel.isdecimal() and 1 <= int(parallel) <= MOST_PARTS_SIDE_BY_SIDE):
        raise ValueError(f"1 to {MOST_PARTS_SIDE_BY_SIDE} installs run side by side")


def _parts_of(args: argparse.Namespace) -> int:
    if not (args.seed.isdecimal() and args.minutes.isdecimal()):
        raise ValueError("the seed and the minutes must be whole numbers")
    _require_parallel(args.parallel)
    return draw_plan(SoakRequest(int(args.seed), int(args.minutes), StackVariant(args.stack_variant))).parts


def _planned(args: argparse.Namespace) -> SoakPlan:
    if not SHORTEST_SOAK_MINUTES <= args.minutes <= LONGEST_SOAK_MINUTES:
        raise ValueError(f"a soak lasts from {SHORTEST_SOAK_MINUTES} to {LONGEST_SOAK_MINUTES} minutes")
    validate_stack_name(args.stack_name)
    request = SoakRequest(args.seed, args.minutes, StackVariant(args.stack_variant), args.part)
    plan = replace(draw_plan(request), commit=os.environ.get("GITHUB_SHA", ""),
                   code_digest=digest_of_code(os.environ.get("GITHUB_SHA", "HEAD")))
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
    summary = {**run_soak(plan, live, args.out / PROGRESS_FILE).summary(),
               "runToken": args.run_token, "stackName": args.stack_name, "teardown": None,
               "signInCallback": recorded_before(args.out, CALLBACK_SYNC)}
    write_outputs((summary, render_markdown(summary)), args.out, args.summary)
    # A part alone cannot prove every fault. The verdict on the image asks for the rest.
    return EXIT_CODES["fail"] if summary["overall"] == "fail" else 0


def _cmd_check(args: argparse.Namespace) -> int:
    """What the soak found and what the deletion of its install added to it."""
    summary = json.loads((args.out / "summary.json").read_text(encoding="utf-8"))
    print(f"Verdict on this part of the soak: {summary['overall']}")
    is_deleted = (summary["teardown"] or {}).get("nothingLeft") is True
    return 0 if summary["overall"] in ("pass", "incomplete") and is_deleted else 1


def _cmd_combine(args: argparse.Namespace) -> int:
    decision, image = _decision(), read_server_image(args.server_image)
    asking = int(decision["runNumber"]) if decision else None
    runs = read_image_runs(image, RunSource(args.repository, gh_json, gh_bytes, asking))
    question = Question(
        args.run_id, image.digest, parse_grounds(args.rig_faults, "the evidence that AWS refused a call"),
        parse_grounds(args.explanations, "the cause that was found"),
        [name.strip() for name in args.claims.split(",") if name.strip()])
    verdict = {**ImageVerdict(question, runs).to_dict(), "decision": decision,
               "serverDigest": image.digest, "serverSource": image.source}
    if decision is None:
        verdict |= {"overall": NOT_A_VERDICT, "wouldBe": verdict["overall"], "exitCode": EXIT_CODES["incomplete"]}
        print("This is not a verdict: only the workflow on trunk gives one.", file=sys.stderr)
    args.out.mkdir(parents=True, exist_ok=True)
    _write_json(args.out / VERDICT_FILE, verdict)
    print(render_verdict(verdict))
    return verdict["exitCode"]


def _cmd_check_dry_run(args: argparse.Namespace) -> int:
    verdict = json.loads((args.out / VERDICT_FILE).read_text(encoding="utf-8"))
    source = RunSource(args.repository, gh_json, gh_bytes)
    problems = problems_of_dry_run(verdict, plan_reader(source, verdict["provingRun"]))
    print("\n".join(["## Dry run", "", *(f"- {problem}" for problem in problems or (DRY_RUN_WORKED,))]))
    return 1 if problems else 0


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
        _record_refused_install(args.out)
    if not summary_file.exists():
        print("The soak left no summary, so there is nothing to add the deletion to.", file=sys.stderr)
        return 0
    teardown_file = args.out / "teardown.json"
    teardown = json.loads(teardown_file.read_text(encoding="utf-8")) if teardown_file.exists() else None
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    _write_json(summary_file, with_teardown(summary, teardown))
    return 0


def _record_refused_install(out: Path) -> None:
    """An install that AWS refused to create leaves the summary of a soak that a refused call broke off."""
    refusal_file, plan_file = out / REFUSAL_FILE, out / PLAN_FILE
    if not (refusal_file.exists() and plan_file.exists()):
        return
    refusal, planned = (json.loads(path.read_text(encoding="utf-8")) for path in (refusal_file, plan_file))
    if refusal["command"] not in STEPS_OF_STACKS:
        return
    request = SoakRequest(planned["seed"], planned["minutes"], StackVariant(planned["stackVariant"]), planned["part"])
    plan = replace(draw_plan(request), commit=planned["commit"], code_digest=planned["codeDigest"])
    call = RefusedCall(**refusal["call"])
    run = SoakRun(plan, problems=[call.error], refused_calls=[call])
    summary = {**run.summary(), "runToken": refusal["runToken"], "stackName": refusal["stackName"],
               "refusedStep": STEPS_OF_STACKS[refusal["command"]], "teardown": None}
    write_outputs((summary, render_markdown(summary)), out, None)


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
    teardown = commands.add_parser("record-teardown", help="Add the deletion of the install to the soak's summary.")
    teardown.add_argument("--out", type=Path, required=True)
    teardown.set_defaults(handler=_cmd_record_teardown)
    check = commands.add_parser("check", help="Fail unless the part and the deletion of its install were good.")
    check.add_argument("--out", type=Path, required=True)
    check.set_defaults(handler=_cmd_check)
    _add_matrix_parser(commands)
    _add_verdict_parsers(commands)
    return parser


def _add_matrix_parser(commands: Any) -> None:
    matrix = commands.add_parser("matrix", help="Print the jobs of a run as outputs of a step.")
    for name in ("--run-id", "--case-set", "--stack-variant", "--server-image"):
        matrix.add_argument(name, required=True)
    for name in ("--cases", "--seed", "--minutes", "--parallel", "--good-image-uri", "--bad-image-uri"):
        matrix.add_argument(name, default="")
    matrix.set_defaults(handler=_cmd_matrix)


def _add_verdict_parsers(commands: Any) -> None:
    combine = commands.add_parser("combine", help="Judge every soak of one server image together.")
    combine.add_argument("--server-image", required=True)
    combine.add_argument("--run-id", type=int, required=True, help="The run whose parts are to prove the image.")
    combine.add_argument("--repository", default="honua-io/honua-release")
    combine.add_argument("--rig-faults", default="", metavar="ATTEMPT=EVIDENCE",
                         help="One line for each red attempt that a refused AWS call of the suite caused.")
    combine.add_argument("--explanations", default="", metavar="ATTEMPT=TEXT",
                         help="One line for each red attempt of any server, with its cause. It changes no result.")
    combine.add_argument("--claims", default="", metavar="FAULT,...",
                         help="The faults the verdict is used to prove; it is a fail when no part proved one of them.")
    combine.add_argument("--out", type=Path, required=True)
    combine.set_defaults(handler=_cmd_combine)
    dry_run = commands.add_parser("check-dry-run", help="Fail unless a dry run went as a soak would, up to AWS.")
    dry_run.add_argument("--repository", default="honua-io/honua-release")
    dry_run.add_argument("--out", type=Path, required=True, help="Where combine wrote its verdict on the dry run.")
    dry_run.set_defaults(handler=_cmd_check_dry_run)


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except (InjectionGuardError, ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"live-failure-soak error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
