"""What a soak proved: one verdict for each injection and one for the whole."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
import statistics
from typing import Any

from ..evaluator import COUNT_KEYS
from ..models import CaseResult, OutcomeStatus
from .faults import NOT_COVERED, ExpectedOutcome
from .ledger import LedgerVerdict
from .plan import PlannedInjection, SoakPlan

SUMMARY_SCHEMA = "honua.live-failure-soak/v1"
MAX_CELL_CHARACTERS = 400


class InjectionOutcome(str, Enum):
    HEALED = "healed"
    ESCALATED = "escalated"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"
    RIG_FAULT = "rig_fault"
    NOT_REACHED = "not_reached"


PROVEN = (InjectionOutcome.HEALED, InjectionOutcome.ESCALATED)


@dataclass(frozen=True)
class InjectionVerdict:
    planned: PlannedInjection
    result: CaseResult | None = None
    # From the case's own end until requests and alarms were as quiet as before the soak.
    settled_seconds: float | None = None
    problems: tuple[str, ...] = ()

    @property
    def outcome(self) -> InjectionOutcome:
        if self.result is None:
            return InjectionOutcome.NOT_REACHED
        if self.result.status is OutcomeStatus.RIG_FAULT:
            return InjectionOutcome.RIG_FAULT
        if self.result.status is OutcomeStatus.INCONCLUSIVE and not self.problems:
            return InjectionOutcome.INCONCLUSIVE
        if self.result.status is not OutcomeStatus.PASS or self.problems:
            return InjectionOutcome.FAILED
        return InjectionOutcome(self.planned.fault.outcome.value)

    @property
    def detail(self) -> str:
        return "; ".join(filter(None, [self.result.error if self.result else "", *self.problems]))

    def to_dict(self) -> dict[str, Any]:
        return {**self.planned.to_dict(), "outcome": self.outcome.value, "settledSeconds": self.settled_seconds,
                "problems": list(self.problems), "case": self.result.to_dict() if self.result else None}


@dataclass
class SoakRun:
    plan: SoakPlan
    verdicts: list[InjectionVerdict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    ledger: LedgerVerdict | None = None
    load: dict[str, Any] = field(default_factory=dict)

    @property
    def every_verdict(self) -> list[InjectionVerdict]:
        """Also of the planned injections the run ended before."""
        reached = {item.planned.number for item in self.verdicts}
        return self.verdicts + [InjectionVerdict(item) for item in self.plan.injections if item.number not in reached]

    @property
    def reasons(self) -> list[str]:
        reasons = [f"injection {item.planned.number} ({item.planned.fault.fault_id}) {item.outcome.value}"
                   + (f": {item.detail}" if item.detail else "")
                   for item in self.every_verdict if item.outcome not in PROVEN]
        if self.ledger is None:
            reasons.append("the acknowledged writes were not verified")
        return [*reasons, *self.problems]

    def summary(self) -> dict[str, Any]:
        verdicts, reasons = self.every_verdict, self.reasons
        results = [item.result for item in verdicts if item.result]
        statuses = Counter(result.status.value for result in results)
        outcomes = Counter(item.outcome.value for item in verdicts)
        return {
            "schema": SUMMARY_SCHEMA, "overall": "fail" if reasons else "pass", "exitCode": 1 if reasons else 0,
            "seed": self.plan.request.seed, "minutes": self.plan.request.minutes,
            "stackVariant": self.plan.request.variant.value,
            "plannedCount": len(verdicts), "executedCount": sum(result.executed for result in results),
            "counts": {name: statuses[name] for name in COUNT_KEYS},
            "outcomes": {outcome.value: outcomes[outcome.value] for outcome in InjectionOutcome},
            "recoverySeconds": _spread(verdicts, ExpectedOutcome.HEALED),
            "toldSeconds": _spread(verdicts, ExpectedOutcome.ESCALATED),
            "reasons": reasons, "ledger": self.ledger.to_dict() if self.ledger else None, "load": self.load,
            "injections": [item.to_dict() for item in verdicts], "notCovered": NOT_COVERED}


def _spread(verdicts: list[InjectionVerdict], expected: ExpectedOutcome) -> dict[str, float | None]:
    """Of every measured time, also one that missed its limit."""
    times = [item.result.recovery_seconds for item in verdicts if item.planned.fault.outcome is expected
             and item.result and item.result.recovery_seconds is not None]
    return {"mean": round(statistics.fmean(times), 1), "worst": round(max(times), 1)} if times else {
        "mean": None, "worst": None}


def render_markdown(summary: dict[str, Any]) -> str:
    outcomes = ", ".join(f"{count} {name.replace('_', ' ')}" for name, count in summary["outcomes"].items() if count)
    recovery = summary["recoverySeconds"]
    lines = [
        f"## Live failure soak: **{summary['overall'].upper()}**", "",
        f"Seed {summary['seed']}, {summary['stackVariant']}, {summary['plannedCount']} injections: {outcomes}. "
        f"Mean recovery {recovery['mean']} s, worst {recovery['worst']} s.", "",
        *[f"- {reason}" for reason in summary["reasons"]], "",
        "| # | Fault | Overlapping | Outcome | Seconds | Limit | Detail |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for item in summary["injections"]:
        case = item["case"] or {}
        detail = " ".join("; ".join([case.get("error", ""), *item["problems"]]).replace("|", "/").split())
        lines.append(f"| {item['number']} | `{item['fault']}` | {'yes' if item['overlapping'] else 'no'} | "
                     f"{item['outcome']} | {case.get('recoverySeconds')} | {item['maxRecoverySeconds']} | "
                     f"{detail[:MAX_CELL_CHARACTERS]} |")
    lines += ["", "Not covered: " + "; ".join(f"{name} (needs {needs})" for name, needs in summary["notCovered"].items())]
    return "\n".join(lines) + "\n"
