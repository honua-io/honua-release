"""What a case must show besides its outcome: facts that name the cause of its fault."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
from pathlib import Path
import re
from typing import Any, Callable

NO_ACCESS = "no access"
# Gives the role that runs the cases the right to read the server's log.
LOG_ACCESS = "honua-iac#663"
HELD_FACTS = 3
HELD_FACT_LENGTH = 300
PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")

Fact = dict[str, Any]


class EvidenceSource(str, Enum):
    INBOX = "inbox"
    ALARM = "alarm"
    STACK_EVENT = "stack-event"
    ECS = "ecs"
    LOG = "log"
    PROBE = "probe"
    JOB = "job"


class Demand(str, Enum):
    ONCE = "once"
    NEVER = "never"
    ALWAYS = "always"


class EvidenceStatus(str, Enum):
    FOUND = "found"
    MISSING = "missing"
    # An open issue provides it; its absence fails the case once that issue is closed.
    EXPECTED_MISSING = "expected-missing"
    # The role that runs the cases may not read the source yet; this too fails the case once that issue is closed.
    UNAVAILABLE = "unavailable"
    NOT_APPLICABLE = "not-applicable"


@dataclass(frozen=True)
class CauseEvidence:
    """A fact matches when every named field matches its pattern, in any one of the alternatives.

    `{name}` in a pattern stands for any of the values the run learned under that name.
    """

    shows: str
    source: EvidenceSource
    alternatives: tuple[dict[str, str], ...]
    demand: Demand = Demand.ONCE
    provided_by: tuple[str, ...] = ()
    # Each value the run learned under this name needs its own proof; without any there is nothing to prove.
    for_each: str = ""


@dataclass(frozen=True)
class SourceRead:
    facts: tuple[Fact, ...] = ()
    problem: str = ""
    refused: bool = False


@dataclass(frozen=True)
class IssueStates:
    """Which issues were open when the run was planned; the whole run is judged by that one reading."""

    states: dict[str, str] = field(default_factory=dict)

    def is_open(self, reference: str) -> bool:
        if reference not in self.states:
            raise ValueError(f"the state of {reference} was not read when the run was planned")
        return self.states[reference] in ("open", NO_ACCESS)


@dataclass(frozen=True)
class EvidenceSettings:
    issues: IssueStates = field(default_factory=IssueStates)
    out_dir: Path | None = None


@dataclass(frozen=True)
class EvidenceJudge:
    issues: IssueStates
    values: dict[str, tuple[str, ...]]
    # Applied to every fact before it is cut short, because half a credential is not recognised as one.
    redact: Callable[[Any], Any]

    def judge(self, item: CauseEvidence, read: SourceRead) -> dict[str, Any]:
        waits_for = (LOG_ACCESS,) if read.refused else item.provided_by
        open_issues = [reference for reference in waits_for if self.issues.is_open(reference)]
        status, held = self._status(item, read)
        if status is EvidenceStatus.MISSING and open_issues:
            status = EvidenceStatus.UNAVAILABLE if read.refused else EvidenceStatus.EXPECTED_MISSING
        return {"shows": item.shows, "source": item.source.value, "status": status.value,
                "providedBy": list(waits_for), "openIssues": open_issues, "held": held}

    def _status(self, item: CauseEvidence, read: SourceRead) -> tuple[EvidenceStatus, str]:
        if item.for_each and not self.values.get(item.for_each):
            return EvidenceStatus.NOT_APPLICABLE, ""
        if read.problem:
            return EvidenceStatus.MISSING, f"could not be read: {read.problem}"
        proofs = [self.values] if not item.for_each else [
            {**self.values, item.for_each: (value,)} for value in self.values[item.for_each]]
        lacking = [facts for holds, facts in (_proof(item, read.facts, values) for values in proofs) if not holds]
        if lacking:
            return EvidenceStatus.MISSING, self._held(lacking[0])
        return EvidenceStatus.FOUND, self._held(_proof(item, read.facts, proofs[0])[1])

    def _held(self, facts: list[Fact]) -> str:
        shown = [json.dumps(self.redact(fact))[:HELD_FACT_LENGTH] for fact in facts[-HELD_FACTS:]]
        return f"{len(facts)} entries" + (f", the last: {'; '.join(shown)}" if shown else "")


def _proof(item: CauseEvidence, facts: tuple[Fact, ...], values: dict[str, tuple[str, ...]]) -> tuple[bool, list[Fact]]:
    """Whether the facts meet the demand, and the facts a reader needs to see why."""
    matching = [fact for fact in facts if _matches(item, fact, values)]
    others = [fact for fact in facts if fact not in matching]
    if item.demand is Demand.NEVER:
        return not matching, matching
    if item.demand is Demand.ALWAYS:
        return bool(facts) and not others, others or matching
    return bool(matching), matching or others


def _matches(item: CauseEvidence, fact: Fact, values: dict[str, tuple[str, ...]]) -> bool:
    return any(all(name in fact and _found(pattern, fact[name], values) for name, pattern in fields.items())
               for fields in item.alternatives)


def _found(pattern: str, value: Any, values: dict[str, tuple[str, ...]]) -> bool:
    if any(not values.get(name) for name in PLACEHOLDER_RE.findall(pattern)):
        return False
    known = PLACEHOLDER_RE.sub(lambda match: f"(?:{'|'.join(map(re.escape, values[match[1]]))})", pattern)
    return re.search(known, value if isinstance(value, str) else json.dumps(value)) is not None
