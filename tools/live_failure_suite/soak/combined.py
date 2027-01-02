"""One verdict for a server image from all soak attempts of its source: no single install has time for every fault."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from ..assertions import observed_at
from ..models import StackVariant
from .candidate_runs import ImageRuns, PartAttempt
from .coverage import missing_proof, notices, overlap_counts, unproven_claims
from .report import EXIT_CODES, NOT_DELETED, SUMMARY_SCHEMA, UNVERIFIED_WRITES, overall_of

COMBINED_SCHEMA = "honua.live-failure-soak-combined/v4"
# Parts that differ in one of these did not test the same thing.
SHARED_FACTS = ("schema", "seed", "minutes", "stackVariant", "parts", "catalogue", "codeDigest", "serverDigest")
# A part repeats another only when the same code injects the same faults into the same kind of install.
REPEATED_FACTS = ("seed", "minutes", "stackVariant", "catalogue", "commit")
OWN_VERDICT = "its own verdict is fail"
FAILED_STEPS = "failed steps: "
NAMED_IN_A_REFUSAL = ("called", "code", "at")


def parse_grounds(lines: str, what: str) -> dict[str, str]:
    """One line for each attempt: ATTEMPT=GROUND."""
    grounds = {}
    for line in filter(None, map(str.strip, lines.splitlines())):
        token, _, ground = (part.strip() for part in line.partition("="))
        if not ground:
            raise ValueError(f"{token} needs {what}: ATTEMPT=...")
        grounds[token] = ground
    return grounds


@dataclass(frozen=True)
class Question:
    """Which run is to prove the image, and what whoever asks says of its red attempts."""

    proving_run: int
    digest: str
    # The evidence that AWS refused the suite a call, by attempt.
    excuses: dict[str, str] = field(default_factory=dict)
    # Why an attempt was red, by attempt. It is shown and changes no result.
    explanations: dict[str, str] = field(default_factory=dict)
    # The faults that whoever relies on the verdict says it proves.
    claims: Sequence[str] = ()


@dataclass(frozen=True)
class JudgedAttempt:
    attempt: PartAttempt
    problems: list[str]
    is_excused: bool = False
    # What keeps it from being set aside.
    objection: str = ""

    @property
    def result(self) -> str:
        return "good" if not self.problems else "excused" if self.is_excused else "red"

    def to_dict(self) -> dict[str, Any]:
        item, summary = self.attempt, self.attempt.summary or {}
        facts = ("stackName", "startedAt", "endedAt", "overall", "teardown", "overlaps", "refusedCalls")
        return {"attempt": item.token, "runId": item.run_id, "part": item.part, "commit": item.commit,
                "serverDigest": item.image.digest, "serverSource": item.image.source,
                "result": self.result, "problems": self.problems, "objection": self.objection,
                **{name: summary.get(name) for name in facts}}


class ImageVerdict:
    def __init__(self, question: Question, runs: ImageRuns) -> None:
        self._question, self._runs = question, runs
        if unknown := question.excuses.keys() - {item.token for item in runs.attempts}:
            raise ValueError(f"no soak attempt of this server is {', '.join(sorted(unknown))}")
        known = {item.token for item in (*runs.attempts, *runs.of_other_servers)}
        if unknown := question.explanations.keys() - known:
            raise ValueError(f"no soak attempt is {', '.join(sorted(unknown))}")
        own = [item for item in runs.attempts if self._is_own(item)]
        self._good = {item.part: item.summary for item in own if not problems_of(item)}
        self._judged = [self._judge(item) for item in runs.attempts]

    def to_dict(self) -> dict[str, Any]:
        own = [item for item in self._judged if self._is_own(item.attempt)]
        reasons = [*self._runs.gaps, *self._attempt_reasons(), *_differences(own)]
        return {"schema": COMBINED_SCHEMA, "provingRun": self._question.proving_run,
                "claims": list(self._question.claims), **self._proof(reasons), "notices": notices(),
                "excuses": self._question.excuses, "explanations": self._question.explanations,
                "attempts": [item.to_dict() for item in self._judged],
                "earlierServers": [item.to_dict() for item in self._red_of_earlier_servers()],
                "notCounted": [item.to_dict() for item in self._runs.not_counted]}

    def _red_of_earlier_servers(self) -> list[JudgedAttempt]:
        judged = [JudgedAttempt(item, problems_of(item)) for item in self._runs.of_other_servers
                  if item.run_id < self._question.proving_run]
        return [item for item in judged if item.problems]

    def _is_own(self, item: PartAttempt) -> bool:
        return (item.run_id, item.image.digest) == (self._question.proving_run, self._question.digest)

    def _judge(self, item: PartAttempt) -> JudgedAttempt:
        problems = problems_of(item)
        if not problems or item.token not in self._question.excuses:
            return JudgedAttempt(item, problems)
        unexplained = "; ".join(unexplained_problems(item))
        objection = (f"no refused call explains this: {unexplained}" if unexplained
                     else self._why_not_repeated(item))
        return JudgedAttempt(item, problems, not objection, objection)

    def _why_not_repeated(self, item: PartAttempt) -> str:
        """Another variant or seed injects other faults, so its success says nothing about the red attempt."""
        red, good = item.summary or {}, self._good.get(item.part) or {}
        if good and all(red.get(name) == good[name] for name in REPEATED_FACTS):
            return ""
        return (f"run {self._question.proving_run} has no good part {item.part} "
                f"with the same {', '.join(REPEATED_FACTS)}")

    def _attempt_reasons(self) -> list[str]:
        """Each part may have one attempt excused in all runs together."""
        reasons = [f"attempt {item.attempt.token}: {item.objection or '; '.join(item.problems)}"
                   for item in self._judged if item.result == "red"]
        excused, good = defaultdict(list), defaultdict(list)
        for item in self._judged:
            if item.is_excused:
                excused[item.attempt.part].append(item)
            elif item.result == "good":
                good[item.attempt.run_id, item.attempt.part].append(item)
        reasons += [f"part {part} has {len(items)} excused attempts; one is allowed"
                    for part, items in sorted(excused.items()) if len(items) > 1]
        return reasons + [f"part {part} of run {run_id} ran again although an attempt of it was good"
                          for (run_id, part), items in sorted(good.items()) if len(items) > 1]

    def _proof(self, reasons: list[str]) -> dict[str, Any]:
        good = self._good
        if not good:
            return _verdict([], [*reasons, f"no part of run {self._question.proving_run} is without a problem"])
        first = next(iter(good.values()))
        injections = [injection for summary in good.values() for injection in summary["injections"]]
        absent = [str(part) for part in range(1, first["parts"] + 1) if part not in good]
        observed = _oldest([observed_at(summary["endedAt"]) for summary in good.values()])
        missing = [*([f"parts not proven: {', '.join(absent)}"] if absent else []),
                   *(["the time of every part, so how old this proof is"] if observed is None else []),
                   *missing_proof(StackVariant(first["stackVariant"]), injections)]
        return {**{name: first[name] for name in SHARED_FACTS if name != "schema"},
                **_verdict(missing, [*reasons, *unproven_claims(self._question.claims, injections)]),
                "observedAt": observed,
                "overlaps": overlap_counts(injections), "injectionCount": len(injections),
                "needsAnotherVariant": first["needsAnotherVariant"], "notCovered": first["notCovered"]}


def _oldest(times: list[str | None]) -> str | None:
    """A verdict is as old as its oldest part, and undated when one part is."""
    return None if None in times else min(times)


def _verdict(missing: list[str], reasons: list[str]) -> dict[str, Any]:
    overall = overall_of(reasons, missing)
    return {"overall": overall, "exitCode": EXIT_CODES[overall], "reasons": reasons, "missingProof": missing}


def problems_of(item: PartAttempt) -> list[str]:
    """Everything that keeps an attempt from counting; that a part alone is incomplete does not."""
    if not item.is_finished:
        return ["it has not finished"]
    failed = [FAILED_STEPS + ", ".join(item.failed_steps)] if item.failed_steps else []
    summary = item.summary
    if summary is None:
        return ["it left no summary", *failed]
    if not _is_own_summary(item, summary):
        return ["its summary belongs to another run", *failed]
    return list(dict.fromkeys([
        *summary["reasons"], *failed,
        *([OWN_VERDICT] if summary["overall"] not in ("pass", "incomplete") else []),
        *([UNVERIFIED_WRITES] if not summary["ledger"] else []),
        *(["its part number is out of range"] if not 1 <= item.part <= summary["parts"] else []),
        *([NOT_DELETED] if (summary.get("teardown") or {}).get("nothingLeft") is not True else [])]))


def _is_own_summary(item: PartAttempt, summary: dict[str, Any]) -> bool:
    stated = tuple(summary.get(name) for name in ("schema", "runToken", "part", "commit"))
    # A soak that ended before it had read its install states no image.
    digest = summary.get("serverDigest") or item.image.digest
    return (*stated, digest) == (SUMMARY_SCHEMA, item.token, item.part, item.commit, item.image.digest)


def unexplained_problems(item: PartAttempt) -> list[str]:
    """What the attempt's own record does not put down to a refused call of the suite. A finding about the server is
    never explained, so an attempt that has one stays red whenever it was found."""
    problems, record = problems_of(item), item.summary or {}
    own = [call for call in record.get("refusedCalls") or [] if call["isOwn"]]
    if not record.get("rigReasons") or not own or not all(call[name] for call in own for name in NAMED_IN_A_REFUSAL):
        return problems
    # The step that a refused call ended is red because of it.
    explained = {*record["rigReasons"], OWN_VERDICT, f"{FAILED_STEPS}{record.get('refusedStep')}"}
    return [problem for problem in problems if problem not in explained]


def _differences(own: Sequence[JudgedAttempt]) -> list[str]:
    """A soak that ended early may lack a fact, but it may not state another one."""
    summaries = [item.attempt.summary for item in own if item.attempt.summary]
    differing = [name for name in SHARED_FACTS if len({str(item[name]) for item in summaries if item.get(name)}) > 1]
    return [f"the parts belong to different soaks; they differ in {', '.join(differing)}"] if differing else []
