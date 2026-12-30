"""How much a soak must have proven before it may be called a pass."""

from __future__ import annotations

from typing import Any, Iterable

from ..models import StackVariant
from .faults import FAULTS, HARD_WORKER_DEATH

LEAST_PROVEN_OVERLAPS = 3
PROVEN_OUTCOMES = ("healed", "escalated")


HARD_DEATH_NOTICE = (
    "Hard worker death is NOT covered: every worker was asked to stop before it was killed. This soak does not show "
    "that a job finishes when its worker dies without warning.")


def notices() -> list[str]:
    """What a reader of the verdict could otherwise take for granted."""
    return [] if HARD_WORKER_DEATH in FAULTS else [HARD_DEATH_NOTICE]


def unproven_claims(claims: Iterable[str], injections: Iterable[dict[str, Any]]) -> list[str]:
    proven = {item["fault"] for item in injections if item["outcome"] in PROVEN_OUTCOMES}
    return [f"{claim} is claimed, but no part of this soak proved it" for claim in claims if claim not in proven]


def overlap_counts(injections: Iterable[dict[str, Any]]) -> dict[str, int]:
    outcomes = [item["outcome"] for item in injections if item["overlapping"]]
    return {"planned": len(outcomes), "tried": sum(item != "not_reached" for item in outcomes),
            "proven": sum(item in PROVEN_OUTCOMES for item in outcomes),
            "notOverlapping": outcomes.count("not_overlapping")}


def faults_for(variant: StackVariant) -> list[str]:
    return [fault_id for fault_id, fault in FAULTS.items() if fault.fits(variant)]


def missing_proof(variant: StackVariant, injections: Iterable[dict[str, Any]]) -> list[str]:
    """What the injections, of one part of a soak or of all, still leave unproven."""
    proven = [item for item in injections if item["outcome"] in PROVEN_OUTCOMES]
    unproven = sorted(set(faults_for(variant)) - {item["fault"] for item in proven})
    overlaps = overlap_counts(proven)["proven"]
    return [*([f"faults not proven: {', '.join(unproven)}"] if unproven else []),
            *([f"{overlaps} of at least {LEAST_PROVEN_OVERLAPS} overlapping faults proven"]
              if overlaps < LEAST_PROVEN_OVERLAPS else [])]
