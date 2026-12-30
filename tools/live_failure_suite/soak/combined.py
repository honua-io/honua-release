"""One verdict for a soak whose parts ran on an install each, because no single run has time for every fault."""

from __future__ import annotations

from collections import Counter
from typing import Any, Sequence

from ..models import StackVariant
from .coverage import missing_proof, notices, unproven_claims
from .faults import NOT_COVERED
from .report import EXIT_CODES, SUMMARY_SCHEMA, overall_of

COMBINED_SCHEMA = "honua.live-failure-soak-combined/v1"
# Parts that differ in one of these did not test the same thing.
SHARED_FACTS = ("schema", "seed", "minutes", "stackVariant", "parts", "catalogue", "commit", "serverImage")


def combine_parts(summaries: Sequence[dict[str, Any]], claims: Sequence[str] = ()) -> dict[str, Any]:
    """The claims are the faults that whoever relies on this verdict says it proves."""
    first = summaries[0]
    if first.get("schema") != SUMMARY_SCHEMA:
        raise ValueError("these are not summaries of a soak")
    differing = [name for name in SHARED_FACTS if any(item.get(name) != first.get(name) for item in summaries)]
    if differing:
        raise ValueError(f"the parts belong to different soaks; they differ in {', '.join(differing)}")
    runs = Counter(item["part"] for item in summaries)
    if repeated := [part for part, count in runs.items() if count > 1]:
        raise ValueError(f"part {repeated[0]} is given more than once")
    absent = [str(part) for part in range(1, first["parts"] + 1) if part not in runs]
    injections = [injection for item in summaries for injection in item["injections"]]
    reasons = [f"part {item['part']}: {reason}" for item in summaries for reason in item["reasons"]]
    reasons += unproven_claims(claims, injections)
    missing = [*([f"parts not run: {', '.join(absent)}"] if absent else []),
               *missing_proof(StackVariant(first["stackVariant"]), injections)]
    overall = overall_of(reasons, missing)
    return {**{name: first[name] for name in SHARED_FACTS}, "schema": COMBINED_SCHEMA, "overall": overall,
            "exitCode": EXIT_CODES[overall], "partsRun": sorted(runs), "injectionCount": len(injections),
            "claims": list(claims), "notices": notices(), "reasons": reasons, "missingProof": missing,
            "notCovered": NOT_COVERED}
