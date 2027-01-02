"""Draws the whole soak from its seed before anything is injected, so that a run can be repeated."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import random
from typing import Any, Sequence

from ..models import StackVariant
from .faults import FAULTS, NOT_COVERED, Fault

PLAN_SCHEMA = "honua.live-failure-soak-plan/v1"
# The last share of each part, once its faults have had their chance to heal alone.
OVERLAPPING_SHARE = 1 / 3
LONGEST_PAUSE_SECONDS = 120


@dataclass(frozen=True)
class SoakRequest:
    seed: int
    minutes: float
    variant: StackVariant
    part: int = 1


@dataclass(frozen=True)
class PlannedInjection:
    number: int
    fault: Fault
    pause_seconds: int
    overlapping: bool

    def to_dict(self) -> dict[str, Any]:
        return {"number": self.number, "fault": self.fault.fault_id, "pauseSeconds": self.pause_seconds,
                "overlapping": self.overlapping, "expectedOutcome": self.fault.outcome.value,
                "recoveryLimit": self.fault.spec.pass_rule.recovery_limit, "reservedSeconds": self.fault.seconds}


def catalogue_digest() -> str:
    """The same seed draws the same faults only from the same catalogue."""
    entries = [[fault.fault_id, fault.weight, fault.seconds, fault.outcome.value, fault.at_most_once, fault.may_overlap,
                fault.spec.pass_rule.max_recovery_seconds] for fault in FAULTS.values()]
    return hashlib.sha256(json.dumps(entries).encode()).hexdigest()


@dataclass(frozen=True)
class SoakPlan:
    request: SoakRequest
    injections: tuple[PlannedInjection, ...]
    # How many installs it takes to inject every fault of the catalogue.
    parts: int = 1
    # The commit of this repository that drew the plan.
    commit: str = ""
    code_digest: str = ""

    @property
    def identity(self) -> dict[str, Any]:
        """What the parts of one soak have in common."""
        return {"seed": self.request.seed, "minutes": self.request.minutes, "stackVariant": self.request.variant.value,
                "parts": self.parts, "catalogue": catalogue_digest(), "commit": self.commit,
                "codeDigest": self.code_digest}

    def to_dict(self) -> dict[str, Any]:
        return {"schema": PLAN_SCHEMA, **self.identity, "part": self.request.part,
                "plannedCount": len(self.injections), "injections": [item.to_dict() for item in self.injections],
                "notCovered": NOT_COVERED}


@dataclass
class _Draft:
    """One part while it is drawn."""

    drawn: list[tuple[Fault, int]] = field(default_factory=list)

    @property
    def spent(self) -> float:
        return sum(fault.seconds + pause for fault, pause in self.drawn)

    def has_room(self, fault: Fault, ends_at: float) -> bool:
        is_spent = fault.at_most_once and fault in (earlier for earlier, _ in self.drawn)
        return not is_spent and self.spent + fault.seconds + LONGEST_PAUSE_SECONDS <= ends_at

    def add(self, fault: Fault, rng: random.Random) -> None:
        self.drawn.append((fault, int(rng.random() * LONGEST_PAUSE_SECONDS)))

    def fill(self, faults: Sequence[Fault], ends_at: float, rng: random.Random) -> None:
        while fitting := [fault for fault in faults if self.has_room(fault, ends_at)]:
            self.add(_draw(rng, fitting, [fault for fault, _ in self.drawn]), rng)


def draw_plan(request: SoakRequest, faults: Sequence[Fault] = tuple(FAULTS.values())) -> SoakPlan:
    """Uses only random(), whose sequence Python keeps the same for a seed in every version."""
    rng = random.Random(request.seed)
    total = request.minutes * 60
    alone_until = total * (1 - OVERLAPPING_SHARE)
    fitting = [fault for fault in faults if fault.fits(request.variant)]
    drafts = _deal(fitting, alone_until, rng)
    planned = []
    for draft in drafts:
        draft.fill(fitting, alone_until, rng)
        alone = len(draft.drawn)
        draft.fill([fault for fault in fitting if fault.may_overlap], total, rng)
        planned.append(_numbered(draft, alone))
    if not 1 <= request.part <= len(planned):
        raise ValueError(f"this soak has parts 1 to {len(planned)}, not {request.part}")
    return SoakPlan(request, planned[request.part - 1], len(planned))


def _deal(faults: Sequence[Fault], ends_at: float, rng: random.Random) -> list[_Draft]:
    """Every fault once, in a drawn order, each into the first part that has room for it."""
    drafts: list[_Draft] = []
    waiting = list(faults)
    while waiting:
        fault = _draw(rng, waiting, [])
        waiting.remove(fault)
        draft = next((item for item in drafts if item.has_room(fault, ends_at)), None)
        if draft is None:
            draft = _Draft()
            drafts.append(draft)
        if not draft.has_room(fault, ends_at):
            raise ValueError(f"the soak is too short for {fault.fault_id}")
        draft.add(fault, rng)
    return drafts


def _numbered(draft: _Draft, alone: int) -> tuple[PlannedInjection, ...]:
    """The first ones alone, every later one with a second fault on top."""
    return tuple(
        PlannedInjection(number, fault if number <= alone else fault.with_second_fault(), pause, number > alone)
        for number, (fault, pause) in enumerate(draft.drawn, start=1))


def _draw(rng: random.Random, faults: Sequence[Fault], drawn: list[Fault]) -> Fault:
    """Every earlier draw makes a fault less likely, so that a part shows a variety."""
    weights = [fault.weight / (1 + drawn.count(fault)) ** 2 for fault in faults]
    point = rng.random() * sum(weights)
    for fault, weight in zip(faults, weights):
        point -= weight
        if point < 0:
            return fault
    return faults[-1]
