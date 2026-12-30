"""Draws the whole soak from its seed before anything is injected, so that a run can be repeated."""

from __future__ import annotations

from dataclasses import dataclass
import random
from typing import Any

from ..models import StackVariant
from .faults import FAULTS, NOT_COVERED, Fault

PLAN_SCHEMA = "honua.live-failure-soak-plan/v1"
# The last part of a soak, once every fault has had its chance to heal alone.
OVERLAPPING_SHARE = 1 / 3
LONGEST_PAUSE_SECONDS = 120


@dataclass(frozen=True)
class SoakRequest:
    seed: int
    minutes: float
    variant: StackVariant


@dataclass(frozen=True)
class PlannedInjection:
    number: int
    fault: Fault
    pause_seconds: int
    overlapping: bool

    def to_dict(self) -> dict[str, Any]:
        return {"number": self.number, "fault": self.fault.fault_id, "pauseSeconds": self.pause_seconds,
                "overlapping": self.overlapping, "expectedOutcome": self.fault.outcome.value,
                "maxRecoverySeconds": self.fault.spec.pass_rule.max_recovery_seconds,
                "reservedSeconds": self.fault.seconds}


@dataclass(frozen=True)
class SoakPlan:
    request: SoakRequest
    injections: tuple[PlannedInjection, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"schema": PLAN_SCHEMA, "seed": self.request.seed, "minutes": self.request.minutes,
                "stackVariant": self.request.variant.value, "plannedCount": len(self.injections),
                "injections": [item.to_dict() for item in self.injections], "notCovered": NOT_COVERED}


def draw_plan(request: SoakRequest) -> SoakPlan:
    """Uses only random(), whose sequence Python keeps the same for a seed in every version."""
    rng = random.Random(request.seed)
    total = request.minutes * 60
    injections: list[PlannedInjection] = []
    spent = 0.0
    while True:
        overlapping = spent >= total * (1 - OVERLAPPING_SHARE)
        drawn = [item.fault.fault_id for item in injections]
        available = _still_available(request, drawn)
        fault = _draw(rng, [item for item in available if item.may_overlap] if overlapping else available, drawn)
        if fault is None:
            break
        pause = int(rng.random() * LONGEST_PAUSE_SECONDS)
        if spent + fault.seconds + pause > total:
            break
        spent += fault.seconds + pause
        injections.append(PlannedInjection(
            len(injections) + 1, fault.with_second_fault() if overlapping else fault, pause, overlapping))
    if not injections:
        raise ValueError(f"{request.minutes:.0f} minutes are too short for a single fault")
    return SoakPlan(request, tuple(injections))


def _still_available(request: SoakRequest, drawn: list[str]) -> list[Fault]:
    return [fault for fault in FAULTS.values()
            if fault.fits(request.variant) and not (fault.at_most_once and fault.fault_id in drawn)]


def _draw(rng: random.Random, faults: list[Fault], drawn: list[str]) -> Fault | None:
    """Every earlier draw makes a fault less likely, so that a short soak still shows a variety."""
    weights = [fault.weight / (1 + drawn.count(fault.fault_id)) ** 2 for fault in faults]
    point = rng.random() * sum(weights)
    for fault, weight in zip(faults, weights):
        point -= weight
        if point < 0:
            return fault
    return faults[-1] if faults else None
