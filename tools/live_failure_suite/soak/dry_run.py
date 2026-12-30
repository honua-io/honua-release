"""Judges a dry run: every part planned its soak on GitHub, none reached AWS, and the verdict does not take it for a soak."""

from __future__ import annotations

from typing import Any, Callable, Iterator

from .candidate_runs import RunSource, install_id, read_report

STOP_STEP = "Stop a dry run before AWS"
PLAN_FILE = "soak-plan.json"
# Reads a file of one part's report, by the token of the attempt; None when there is none.
ReadPlan = Callable[[str], dict[str, Any] | None]


def plan_reader(source: RunSource, run_id: int) -> ReadPlan:
    return lambda token: read_report(source, run_id, (token, PLAN_FILE))


def problems_of_dry_run(verdict: dict[str, Any], read_plan: ReadPlan) -> list[str]:
    """Empty when the matrix, the names of its jobs, the reports and the verdict work together as a soak needs it."""
    run_id = verdict["provingRun"]
    parts = [item for item in verdict["notCounted"] if item["runId"] == run_id]
    return [*_problems_of_verdict(verdict, run_id), *_problems_of_parts(parts, read_plan)]


def _problems_of_verdict(verdict: dict[str, Any], run_id: int) -> Iterator[str]:
    counted = [item["attempt"] for item in verdict["attempts"] if item["runId"] == run_id]
    if counted:
        yield f"the verdict counts the dry run as a soak: {', '.join(counted)}"
    if verdict["overall"] != "fail":
        yield f"the verdict on a dry run is {verdict['overall']} and not fail"


def _problems_of_parts(parts: list[dict[str, Any]], read_plan: ReadPlan) -> Iterator[str]:
    plans = {}
    for item in parts:
        if item["part"] is None or STOP_STEP not in item["reason"]:
            yield f"part {item['part']} did not end where a dry run stops: {item['reason']}"
            continue
        token = f"{install_id(item['runId'], item['part'])}-{item['attempt']}"
        plan = read_plan(token)
        if plan is None:
            yield f"attempt {token} left no plan in its report"
        elif plan["part"] != item["part"]:
            yield f"the report of attempt {token} has the plan of part {plan['part']}"
        else:
            plans[item["part"]] = plan
    yield from _problems_of_plans(plans)


def _problems_of_plans(plans: dict[int, dict[str, Any]]) -> Iterator[str]:
    if not plans:
        yield "no part of the dry run left a plan"
        return
    wanted = max(plan["parts"] for plan in plans.values())
    if absent := [str(part) for part in range(1, wanted + 1) if part not in plans]:
        yield f"parts without a plan: {', '.join(absent)}"
    for name in ("seed", "minutes", "stackVariant", "catalogue", "codeDigest", "parts"):
        if len({plan[name] for plan in plans.values()}) > 1:
            yield f"the parts differ in {name}"
