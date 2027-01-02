"""What a soak proved: one verdict for each injection and one for the whole."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
import statistics
from typing import Any

from ..aws_calls import RefusedCall
from ..evaluator import COUNT_KEYS
from ..models import CaseResult, OutcomeStatus
from ..ops_inbox import distinct_kinds
from .coverage import faults_for, missing_proof, notices, overlap_counts
from .faults import FAULTS, NOT_COVERED, ExpectedOutcome
from .ledger import LedgerVerdict
from .plan import PlannedInjection, SoakPlan
from .procedures import OVERLAP_NOTE
from .rig_evidence import RigEvidence

SUMMARY_SCHEMA = "honua.live-failure-soak/v3"
MAX_CELL_CHARACTERS = 400


class InjectionOutcome(str, Enum):
    HEALED = "healed"
    ESCALATED = "escalated"
    # Both faults healed, but the first had done so before the second came. It counts for nothing.
    NOT_OVERLAPPING = "not_overlapping"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"
    RIG_FAULT = "rig_fault"
    NOT_REACHED = "not_reached"


ACCEPTED = (InjectionOutcome.HEALED, InjectionOutcome.ESCALATED, InjectionOutcome.NOT_OVERLAPPING)
NOT_DELETED = "its install was not proven to be deleted"
NO_TIME_LEFT = "no time was left"
UNVERIFIED_WRITES = "the acknowledged writes were not verified"
EXIT_CODES = {"pass": 0, "fail": 1, "incomplete": 2}


@dataclass(frozen=True)
class InjectionVerdict:
    planned: PlannedInjection
    result: CaseResult | None = None
    # From the case's own end until requests and alarms were as quiet as before the soak.
    settled_seconds: float | None = None
    problems: tuple[str, ...] = ()
    # When the fault started. Empty when none did, so that nothing was under test.
    fault_at: str = ""
    # What the load met during the case, as evidence that the fault was felt.
    failed_requests: int = 0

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
        if self.planned.overlapping and not self._was_overlap_seen(self.result):
            return InjectionOutcome.NOT_OVERLAPPING
        return InjectionOutcome(self.planned.fault.outcome.value)

    @property
    def detail(self) -> str:
        return "; ".join(filter(None, [self.result.error if self.result else "", *self.problems]))

    @staticmethod
    def _was_overlap_seen(result: CaseResult) -> bool:
        return result.notes.get(OVERLAP_NOTE, {}).get("firstStillFeltAtSeconds") is not None

    @property
    def told_kinds(self) -> list[str]:
        """What a person could read about the fault in the ops inbox, also where nothing had to be told."""
        return list(distinct_kinds(self.result.ops_inbox_records)) if self.result else []

    def to_dict(self) -> dict[str, Any]:
        return {**self.planned.to_dict(), "outcome": self.outcome.value, "settledSeconds": self.settled_seconds,
                "failedRequests": self.failed_requests, "toldKinds": self.told_kinds,
                "problems": list(self.problems), "case": self.result.to_dict() if self.result else None}


@dataclass
class SoakRun:
    plan: SoakPlan
    verdicts: list[InjectionVerdict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    # Lost or unfinished work.
    sweep_problems: list[str] = field(default_factory=list)
    refused_calls: list[RefusedCall] = field(default_factory=list)
    started_at: str = ""
    ended_at: str = ""
    ledger: LedgerVerdict | None = None
    load: dict[str, Any] = field(default_factory=dict)
    server_digest: str = ""
    alarms_on_before: list[str] = field(default_factory=list)

    @property
    def every_verdict(self) -> list[InjectionVerdict]:
        """Also of the planned injections the run ended before."""
        reached = {item.planned.number for item in self.verdicts}
        return self.verdicts + [InjectionVerdict(item) for item in self.plan.injections if item.number not in reached]

    @property
    def reasons(self) -> list[str]:
        return [text for text, _ in self._judged_reasons()]

    @property
    def rig_reasons(self) -> list[str]:
        """Those that a refused call of the suite explains word for word."""
        return [text for text, is_explained in self._judged_reasons() if is_explained]

    def _judged_reasons(self) -> list[tuple[str, bool]]:
        """A refused call explains nothing about an injection once its fault has started."""
        evidence = RigEvidence(self.refused_calls)
        reasons = [(self._reason(item), self._is_explained(item, evidence))
                   for item in self.every_verdict if item.outcome not in ACCEPTED]
        is_before_a_fault = any(not item.fault_at for item in self.every_verdict)
        if self.ledger is None:
            reasons.append((UNVERIFIED_WRITES, is_before_a_fault and evidence.ended(self.problems) and not self.load))
        return reasons + [(text, is_before_a_fault and evidence.explains(text))
                          for text in (*self.problems, *self.sweep_problems)]

    def _is_explained(self, item: InjectionVerdict, evidence: RigEvidence) -> bool:
        if item.result is None:
            return evidence.ended(self.problems)
        return not item.fault_at and all(map(evidence.explains, [item.result.error, *item.problems]))

    @staticmethod
    def _reason(item: InjectionVerdict) -> str:
        name = f"injection {item.planned.number} ({item.planned.fault.fault_id}) {item.outcome.value}"
        return name + (f": {item.detail}" if item.detail else "")

    def summary(self) -> dict[str, Any]:
        verdicts, reasons, variant = self.every_verdict, self.reasons, self.plan.request.variant
        injections = [item.to_dict() for item in verdicts]
        missing = missing_proof(variant, injections)
        overall = overall_of(reasons, missing)
        results = [item.result for item in verdicts if item.result]
        statuses = Counter(result.status.value for result in results)
        outcomes = Counter(item.outcome.value for item in verdicts)
        return {
            "schema": SUMMARY_SCHEMA, "overall": overall, "exitCode": EXIT_CODES[overall],
            **self.plan.identity, "part": self.plan.request.part, "serverDigest": self.server_digest,
            "startedAt": self.started_at, "endedAt": self.ended_at, "overlaps": overlap_counts(injections),
            "sweepProblems": self.sweep_problems, "rigReasons": self.rig_reasons,
            "refusedCalls": [call.to_dict() for call in self.refused_calls],
            "plannedCount": len(verdicts), "executedCount": sum(result.executed for result in results),
            "counts": {name: statuses[name] for name in COUNT_KEYS},
            "outcomes": {outcome.value: outcomes[outcome.value] for outcome in InjectionOutcome},
            "recoverySeconds": _spread(verdicts, ExpectedOutcome.HEALED),
            "toldSeconds": _spread(verdicts, ExpectedOutcome.ESCALATED),
            "notices": notices(), "reasons": reasons, "missingProof": missing, "alarmsOnBefore": self.alarms_on_before,
            "ledger": self.ledger.to_dict() if self.ledger else None, "load": self.load, "injections": injections,
            "needsAnotherVariant": sorted(set(FAULTS) - set(faults_for(variant))), "notCovered": NOT_COVERED}


def with_teardown(summary: dict[str, Any], teardown: dict[str, Any] | None) -> dict[str, Any]:
    """An install that is not proven to be gone turns its part red."""
    if teardown is not None and teardown.get("nothingLeft") is True:
        return {**summary, "teardown": teardown}
    left = "; ".join((teardown or {}).get("left") or []) or "the deletion left no report"
    return {**summary, "teardown": teardown, "overall": "fail", "exitCode": EXIT_CODES["fail"],
            "reasons": [*summary["reasons"], NOT_DELETED], "leftBehind": left}


def overall_of(reasons: list[str], missing: list[str]) -> str:
    return "fail" if reasons else "incomplete" if missing else "pass"


def _spread(verdicts: list[InjectionVerdict], expected: ExpectedOutcome) -> dict[str, float | None]:
    """Of every measured time, also one that missed its limit."""
    times = [item.result.recovery_seconds for item in verdicts if item.planned.fault.outcome is expected
             and item.result and item.result.recovery_seconds is not None]
    return {"mean": round(statistics.fmean(times), 1), "worst": round(max(times), 1)} if times else {
        "mean": None, "worst": None}


def render_markdown(summary: dict[str, Any]) -> str:
    outcomes = ", ".join(f"{count} {name.replace('_', ' ')}" for name, count in summary["outcomes"].items() if count)
    recovery, load = summary["recoverySeconds"], summary["load"]
    lines = [
        f"## Live failure soak: **{summary['overall'].upper()}**", "",
        *[f"**{item}**\n" for item in summary["notices"]],
        f"Seed {summary['seed']}, part {summary['part']} of {summary['parts']}, {summary['stackVariant']}, "
        f"{summary['plannedCount']} injections: {outcomes}. "
        f"Mean recovery {recovery['mean']} s, worst {recovery['worst']} s. "
        f"Overlaps: {summary['overlaps']['proven']} of {summary['overlaps']['tried']} tried were proven. "
        f"Load: {load.get('attempts', 0)} attempts, {load.get('failed', 0)} failed.", "",
        *[f"- {reason}" for reason in summary["reasons"]],
        *[f"- Incomplete: {item}" for item in summary["missingProof"]],
        "", "| # | Fault | Overlapping | Outcome | Seconds | Limit | Failed requests | Detail |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |", *map(_injection_row, summary["injections"]), ""]
    if summary["alarmsOnBefore"]:
        lines.append(f"Already on before the soak, so not judged: {', '.join(summary['alarmsOnBefore'])}\n")
    if summary["needsAnotherVariant"]:
        lines.append(f"Only on another variant: {', '.join(summary['needsAnotherVariant'])}\n")
    lines.append("Not covered: " + "; ".join(
        f"{name} (needs {needs})" for name, needs in summary["notCovered"].items()))
    return "\n".join(lines) + "\n"


def _injection_row(item: dict[str, Any]) -> str:
    case, limit = item["case"] or {}, item["recoveryLimit"]
    detail = " ".join("; ".join(filter(None, [case.get("error", ""), *item["problems"]])).replace("|", "/").split())
    provisional = " (provisional)" if limit["provisional"] else ""
    return (f"| {item['number']} | `{item['fault']}` | {'yes' if item['overlapping'] else 'no'} | {item['outcome']} | "
            f"{case.get('recoverySeconds')} | {limit['seconds']:.0f}{provisional} | "
            f"{item['failedRequests']} | {detail[:MAX_CELL_CHARACTERS]} |")
