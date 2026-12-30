"""One verdict for a soak whose parts ran on an install each, because no single run has time for every fault."""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from ..models import StackVariant
from .campaign import DELETION_STEP, PartAttempt
from .coverage import missing_proof, notices, overlap_counts, unproven_claims
from .report import EXIT_CODES, SUMMARY_SCHEMA, overall_of

COMBINED_SCHEMA = "honua.live-failure-soak-combined/v1"
# Parts that differ in one of these did not test the same thing.
SHARED_FACTS = ("schema", "campaign", "seed", "minutes", "stackVariant", "parts", "catalogue", "commit", "serverImage")
EXCUSABLE_OUTCOMES = ("healed", "escalated", "not_overlapping", "rig_fault", "not_reached")


@dataclass(frozen=True)
class Excuse:
    """Someone's word, with evidence, that AWS or the rig broke an attempt and not the product."""

    token: str
    cause: str

    @classmethod
    def parse(cls, text: str) -> Excuse:
        token, _, cause = text.partition("=")
        if not cause.strip():
            raise argparse.ArgumentTypeError("a rig fault needs its evidence: RUN-ATTEMPT=CAUSE")
        return cls(token, cause.strip())


def combine_attempts(
    attempts: Sequence[PartAttempt], excuses: Sequence[Excuse] = (), claims: Sequence[str] = (),
) -> dict[str, Any]:
    """The claims are the faults that whoever relies on this verdict says it proves."""
    causes = {item.token: item.cause for item in excuses}
    if unknown := set(causes) - {item.token for item in attempts}:
        raise ValueError(f"no attempt of this campaign is {', '.join(sorted(unknown))}")
    green = {item.token: item for item in attempts if not problems_of(item)}
    first = next((item.summary for item in green.values()), None)
    if first is None:
        return _verdict([], ["no part of this campaign is without a problem"], _listed(attempts, causes))
    reasons = [*_attempt_reasons(attempts, causes), *_differences([item.summary for item in green.values()])]
    injections = [injection for item in green.values() for injection in item.summary["injections"]]
    reasons += unproven_claims(claims, injections)
    absent = [str(part) for part in range(1, first["parts"] + 1) if part not in {item.part for item in green.values()}]
    missing = [*([f"parts not proven: {', '.join(absent)}"] if absent else []),
               *missing_proof(StackVariant(first["stackVariant"]), injections)]
    return {**{name: first[name] for name in SHARED_FACTS}, **_verdict(missing, reasons, _listed(attempts, causes)),
            "claims": list(claims), "overlaps": overlap_counts(injections), "injectionCount": len(injections),
            "needsAnotherVariant": first["needsAnotherVariant"], "notCovered": first["notCovered"]}


def problems_of(item: PartAttempt) -> list[str]:
    """Everything that keeps an attempt from counting; that a part alone is incomplete does not."""
    if not item.is_finished:
        return ["it has not finished"]
    failed = [f"failed steps: {', '.join(item.failed_steps)}"] if item.failed_steps else []
    summary = item.summary
    if summary is None:
        return ["it left no summary", *failed]
    stated = summary.get("schema"), summary.get("runToken"), summary.get("part")
    if stated != (SUMMARY_SCHEMA, item.token, item.part):
        return ["its summary belongs to another run", *failed]
    return [*summary["reasons"], *failed,
            *(["its own verdict is fail"] if summary["overall"] not in ("pass", "incomplete") else []),
            *(["its acknowledged writes were not verified"] if not summary["ledger"] else []),
            *(["its part number is out of range"] if not 1 <= item.part <= summary["parts"] else []),
            *(["its install was not proven to be deleted"] if not _is_deleted(summary) else [])]


def _is_deleted(summary: dict[str, Any]) -> bool:
    return (summary.get("teardown") or {}).get("nothingLeft") is True


def _attempt_reasons(attempts: Iterable[PartAttempt], causes: dict[str, str]) -> list[str]:
    """Each part may have one red attempt, and only one that the rig or AWS is shown to have caused."""
    by_part: dict[int, list[PartAttempt]] = defaultdict(list)
    for item in attempts:
        by_part[item.part].append(item)
    reasons = []
    for part, tried in sorted(by_part.items()):
        red = [item for item in tried if problems_of(item)]
        reasons += [f"part {part}, attempt {item.token}: {reason}" for item in red
                    if (reason := _why_not_excused(item, causes))]
        if len(red) > 1:
            reasons.append(f"part {part} has {len(red)} red attempts; one may be repeated")
        if len(tried) - len(red) > 1:
            reasons.append(f"part {part} ran again although an attempt of it was good")
    return reasons


def _why_not_excused(item: PartAttempt, causes: dict[str, str]) -> str:
    problems = "; ".join(problems_of(item))
    if item.token not in causes:
        return problems
    return "" if _may_be_rig_fault(item) else f"no rig fault explains this: {problems}"


def _may_be_rig_fault(item: PartAttempt) -> bool:
    """Lost work, an unhealed fault or an install left behind stays red, whatever else went wrong."""
    if not item.is_finished or DELETION_STEP in item.failed_steps:
        return False
    summary = item.summary
    return summary is None or (
        _is_deleted(summary) and not summary["sweepProblems"]
        and all(injection["outcome"] in EXCUSABLE_OUTCOMES for injection in summary["injections"]))


def _differences(summaries: Sequence[dict[str, Any]]) -> list[str]:
    differing = [name for name in SHARED_FACTS if any(item.get(name) != summaries[0].get(name) for item in summaries)]
    return [f"the parts belong to different soaks; they differ in {', '.join(differing)}"] if differing else []


def _listed(attempts: Iterable[PartAttempt], causes: dict[str, str]) -> list[dict[str, Any]]:
    return [{"part": item.part, "attempt": item.token, "problems": problems_of(item),
             "rigFault": causes.get(item.token), **{name: (item.summary or {}).get(name) for name in (
                 "stackName", "startedAt", "endedAt", "overall", "teardown", "overlaps")}} for item in attempts]


def _verdict(missing: list[str], reasons: list[str], attempts: list[dict[str, Any]]) -> dict[str, Any]:
    overall = overall_of(reasons, missing)
    return {"schema": COMBINED_SCHEMA, "overall": overall, "exitCode": EXIT_CODES[overall], "reasons": reasons,
            "missingProof": missing, "notices": notices(), "attempts": attempts}
