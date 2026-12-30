"""One verdict for a server image from all its soak attempts, because no single install has time for every fault."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from ..models import StackVariant
from .candidate_runs import ImageRuns, PartAttempt
from .coverage import missing_proof, notices, overlap_counts, unproven_claims
from .report import EXIT_CODES, NOT_DELETED, SUMMARY_SCHEMA, UNVERIFIED_WRITES, overall_of
from .soak_code import SoakCode

COMBINED_SCHEMA = "honua.live-failure-soak-combined/v3"
# Parts that differ in one of these did not test the same thing.
SHARED_FACTS = ("schema", "seed", "minutes", "stackVariant", "parts", "catalogue", "codeDigest", "serverDigest")
OWN_VERDICT = "its own verdict is fail"
FAILED_STEPS = "failed steps: "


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
    # The evidence that AWS refused the suite a call, by attempt.
    excuses: dict[str, str] = field(default_factory=dict)
    # The commit that corrected the soak's own code, by attempt.
    corrections: dict[str, str] = field(default_factory=dict)
    # The faults that whoever relies on the verdict says it proves.
    claims: Sequence[str] = ()


@dataclass(frozen=True)
class JudgedAttempt:
    attempt: PartAttempt
    problems: list[str]
    # Why a red attempt does not count against the image; empty when it does, or is good.
    set_aside: str = ""
    # What keeps it from being set aside.
    objection: str = ""

    @property
    def result(self) -> str:
        return "good" if not self.problems else self.set_aside or "red"

    def to_dict(self) -> dict[str, Any]:
        item, summary = self.attempt, self.attempt.summary or {}
        facts = ("stackName", "startedAt", "endedAt", "overall", "teardown", "overlaps", "refusedCalls")
        return {"attempt": item.token, "runId": item.run_id, "part": item.part, "commit": item.commit,
                "result": self.result, "problems": self.problems, "objection": self.objection,
                **{name: summary.get(name) for name in facts}}


class ImageVerdict:
    def __init__(self, question: Question, runs: ImageRuns, code: SoakCode) -> None:
        self._question, self._runs, self._code = question, runs, code
        named = {*question.excuses, *question.corrections}
        if unknown := named - {item.token for item in runs.attempts}:
            raise ValueError(f"no soak attempt of this image is {', '.join(sorted(unknown))}")
        self._proving_commit = next(
            (item.commit for item in runs.attempts if item.run_id == question.proving_run), "")
        self._judged = [self._judge(item) for item in runs.attempts]

    def to_dict(self) -> dict[str, Any]:
        own = [item for item in self._judged if item.attempt.run_id == self._question.proving_run]
        reasons = [*self._runs.gaps, *self._attempt_reasons(), *_differences(own)]
        return {"schema": COMBINED_SCHEMA, "provingRun": self._question.proving_run,
                "claims": list(self._question.claims), **self._proof(own, reasons), "notices": notices(),
                "excuses": self._question.excuses, "corrections": self._question.corrections,
                "attempts": [item.to_dict() for item in self._judged],
                "notCounted": [item.to_dict() for item in self._runs.not_counted]}

    def _judge(self, item: PartAttempt) -> JudgedAttempt:
        problems, token = problems_of(item), item.token
        if not problems or token not in {*self._question.excuses, *self._question.corrections}:
            return JudgedAttempt(item, problems)
        if token in self._question.excuses:
            objection = "; ".join(unexplained_problems(item))
            return JudgedAttempt(item, problems, "" if objection else "excused", objection and (
                f"no refusal of AWS explains this: {objection}"))
        objection = self._objection_to_correction(item)
        return JudgedAttempt(item, problems, "" if objection else "corrected", objection)

    def _objection_to_correction(self, item: PartAttempt) -> str:
        if of_image := image_problems(item):
            return f"this may be the image, so only a new image can answer it: {'; '.join(of_image)}"
        return self._code.why_no_correction(
            self._question.corrections[item.token], (item.commit, self._proving_commit))

    def _attempt_reasons(self) -> list[str]:
        """Each part may have one attempt set aside, on either ground, in all runs together."""
        reasons = [f"attempt {item.attempt.token}: {item.objection or '; '.join(item.problems)}"
                   for item in self._judged if item.result == "red"]
        set_aside, good = defaultdict(list), defaultdict(list)
        for item in self._judged:
            if item.set_aside:
                set_aside[item.attempt.part].append(item)
            elif item.result == "good":
                good[item.attempt.run_id, item.attempt.part].append(item)
        reasons += [f"part {part} has {len(items)} attempts set aside; one is allowed"
                    for part, items in sorted(set_aside.items()) if len(items) > 1]
        return reasons + [f"part {part} of run {run_id} ran again although an attempt of it was good"
                          for (run_id, part), items in sorted(good.items()) if len(items) > 1]

    def _proof(self, own: Sequence[JudgedAttempt], reasons: list[str]) -> dict[str, Any]:
        good = {item.attempt.part: item.attempt.summary for item in own if item.result == "good"}
        if not good:
            return _verdict([], [*reasons, f"no part of run {self._question.proving_run} is without a problem"])
        first = next(iter(good.values()))
        injections = [injection for summary in good.values() for injection in summary["injections"]]
        absent = [str(part) for part in range(1, first["parts"] + 1) if part not in good]
        missing = [*([f"parts not proven: {', '.join(absent)}"] if absent else []),
                   *missing_proof(StackVariant(first["stackVariant"]), injections)]
        return {**{name: first[name] for name in SHARED_FACTS if name != "schema"},
                **_verdict(missing, [*reasons, *unproven_claims(self._question.claims, injections)]),
                "overlaps": overlap_counts(injections), "injectionCount": len(injections),
                "needsAnotherVariant": first["needsAnotherVariant"], "notCovered": first["notCovered"]}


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
    digest = summary.get("serverDigest") or item.digest
    return (*stated, digest) == (SUMMARY_SCHEMA, item.token, item.part, item.commit, item.digest)


def unexplained_problems(item: PartAttempt) -> list[str]:
    """What the attempt's own record does not put down to a refused AWS call."""
    record = item.summary or {}
    explained = set(record.get("rigReasons") or []) if record.get("refusedCalls") else set()
    if not explained:
        return problems_of(item)
    return [problem for problem in problems_of(item) if problem not in explained and problem != OWN_VERDICT]


def image_problems(item: PartAttempt) -> list[str]:
    """What no correction of the soak's code can answer. A soak whose record is gone may have found anything."""
    if not item.is_finished or item.summary is None:
        return [] if item.is_finished and item.never_soaked else problems_of(item)
    record = item.summary
    not_the_images = {*(record.get("rigReasons") or []), *(record.get("soakReasons") or []), OWN_VERDICT, NOT_DELETED}
    return [problem for problem in problems_of(item)
            if problem not in not_the_images and not problem.startswith(FAILED_STEPS)]


def _differences(own: Sequence[JudgedAttempt]) -> list[str]:
    """A soak that ended early may lack a fact, but it may not state another one."""
    summaries = [item.attempt.summary for item in own if item.attempt.summary]
    differing = [name for name in SHARED_FACTS if len({str(item[name]) for item in summaries if item.get(name)}) > 1]
    return [f"the parts belong to different soaks; they differ in {', '.join(differing)}"] if differing else []
