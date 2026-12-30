"""One verdict for a candidate from all its soak runs, because no single run has time for every fault."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from ..models import StackVariant
from .candidate_runs import CandidateRuns, PartAttempt, digest_of
from .coverage import missing_proof, notices, overlap_counts, unproven_claims
from .report import EXIT_CODES, SUMMARY_SCHEMA, UNVERIFIED_WRITES, overall_of

COMBINED_SCHEMA = "honua.live-failure-soak-combined/v2"
# Parts that differ in one of these did not test the same thing.
SHARED_FACTS = ("schema", "campaign", "seed", "minutes", "stackVariant", "parts", "catalogue", "commit", "serverImage")
OWN_VERDICT = "its own verdict is fail"


@dataclass(frozen=True)
class Excuse:
    """Someone's word that a red attempt may be repeated, because AWS refused the suite a call."""

    token: str
    evidence: str

    @classmethod
    def parse(cls, text: str) -> Excuse:
        token, _, evidence = text.partition("=")
        if not evidence.strip():
            raise ValueError("a rig fault needs its evidence: RUN-ATTEMPT=EVIDENCE")
        return cls(token.strip(), evidence.strip())


@dataclass(frozen=True)
class Question:
    """Which campaign is to prove the candidate, and what whoever relies on the verdict says it proves."""

    campaign: str
    excuses: Sequence[Excuse] = ()
    claims: Sequence[str] = ()


def combine_attempts(question: Question, runs: CandidateRuns) -> dict[str, Any]:
    """A red attempt of the candidate counts under any campaign name; only one campaign's good parts prove it."""
    evidence = {item.token: item.evidence for item in question.excuses}
    if unknown := set(evidence) - {item.token for item in runs.attempts}:
        raise ValueError(f"no soak attempt of this candidate is {', '.join(sorted(unknown))}")
    own = [item for item in runs.attempts if item.campaign == question.campaign]
    reasons = [*runs.gaps, *_attempt_reasons(runs.attempts, evidence), *_differences(own)]
    return {"campaign": question.campaign, "claims": list(question.claims), **_proof(question, own, reasons),
            "notices": [*notices(), _candidate_notice(runs)], "attempts": _listed(runs.attempts, evidence),
            "sameImageAtOtherCommits": _listed(runs.of_other_commits, {})}


def _proof(question: Question, own: Sequence[PartAttempt], reasons: list[str]) -> dict[str, Any]:
    green = {item.part: item.summary for item in own if not problems_of(item)}
    if not green:
        return _verdict([], [*reasons, f"no part of campaign {question.campaign} is without a problem"])
    first = next(iter(green.values()))
    injections = [injection for summary in green.values() for injection in summary["injections"]]
    absent = [str(part) for part in range(1, first["parts"] + 1) if part not in green]
    missing = [*([f"parts not proven: {', '.join(absent)}"] if absent else []),
               *missing_proof(StackVariant(first["stackVariant"]), injections)]
    return {**{name: first[name] for name in SHARED_FACTS},
            **_verdict(missing, [*reasons, *unproven_claims(question.claims, injections)]),
            "overlaps": overlap_counts(injections), "injectionCount": len(injections),
            "needsAnotherVariant": first["needsAnotherVariant"], "notCovered": first["notCovered"]}


def _verdict(missing: list[str], reasons: list[str]) -> dict[str, Any]:
    overall = overall_of(reasons, missing)
    return {"schema": COMBINED_SCHEMA, "overall": overall, "exitCode": EXIT_CODES[overall], "reasons": reasons,
            "missingProof": missing}


def problems_of(item: PartAttempt) -> list[str]:
    """Everything that keeps an attempt from counting; that a part alone is incomplete does not."""
    if not item.is_finished:
        return ["it has not finished"]
    failed = [f"failed steps: {', '.join(item.failed_steps)}"] if item.failed_steps else []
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
        *(["its install was not proven to be deleted"] if not _is_deleted(summary) else [])]))


def _is_own_summary(item: PartAttempt, summary: dict[str, Any]) -> bool:
    stated = tuple(summary.get(name) for name in ("schema", "runToken", "campaign", "part", "commit"))
    # A soak that ended before it had read its install states no image.
    image = summary.get("serverImage") or item.candidate.image
    return stated == (SUMMARY_SCHEMA, item.token, item.campaign, item.part, item.candidate.commit) and (
        digest_of(image) == digest_of(item.candidate.image))


def _is_deleted(summary: dict[str, Any]) -> bool:
    return (summary.get("teardown") or {}).get("nothingLeft") is True


def _attempt_reasons(attempts: Iterable[PartAttempt], evidence: dict[str, str]) -> list[str]:
    """Each part may have one red attempt in all campaigns together, and only one that a refusal of AWS explains."""
    red, good = defaultdict(list), defaultdict(list)
    for item in attempts:
        if problems_of(item):
            red[item.part].append(item)
        else:
            good[item.campaign, item.part].append(item)
    reasons = [f"campaign {item.campaign}, part {part}, attempt {item.token}: {reason}"
               for part, tried in sorted(red.items()) for item in tried if (reason := _why_it_counts(item, evidence))]
    reasons += [f"part {part} has {len(tried)} red attempts; one may be repeated"
                for part, tried in sorted(red.items()) if len(tried) > 1]
    return reasons + [f"campaign {campaign}, part {part} ran again although an attempt of it was good"
                      for (campaign, part), tried in sorted(good.items()) if len(tried) > 1]


def _why_it_counts(item: PartAttempt, evidence: dict[str, str]) -> str:
    if item.token not in evidence:
        return "; ".join(problems_of(item))
    unexplained = unexplained_problems(item)
    return f"no refusal of AWS explains this: {'; '.join(unexplained)}" if unexplained else ""


def unexplained_problems(item: PartAttempt) -> list[str]:
    """What the attempt's own record does not put down to a refused AWS call. Each of these is the product's."""
    record = item.summary or {}
    explained = set(record.get("rigReasons") or []) if record.get("refusedCalls") else set()
    if not explained:
        return problems_of(item)
    return [problem for problem in problems_of(item) if problem not in explained and problem != OWN_VERDICT]


def _differences(own: Sequence[PartAttempt]) -> list[str]:
    """A soak that ended early may lack a fact, but it may not state another one."""
    summaries = [item.summary for item in own if item.summary]
    differing = [name for name in SHARED_FACTS if len({str(item[name]) for item in summaries if item.get(name)}) > 1]
    return [f"the parts belong to different soaks; they differ in {', '.join(differing)}"] if differing else []


def _candidate_notice(runs: CandidateRuns) -> str:
    red = sum(bool(problems_of(item)) for item in runs.of_other_commits)
    return ("This verdict is about one server image tested by one commit of this repository; another commit is another "
            f"candidate and starts clean. The same image had {len(runs.of_other_commits)} soak attempts at other "
            f"commits, {red} of them with problems. They are listed and do not count.")


def _listed(attempts: Iterable[PartAttempt], evidence: dict[str, str]) -> list[dict[str, Any]]:
    facts = ("stackName", "startedAt", "endedAt", "overall", "teardown", "overlaps", "refusedCalls")
    return [{"campaign": item.campaign, "part": item.part, "attempt": item.token, "commit": item.candidate.commit,
             "problems": problems_of(item), "excuse": evidence.get(item.token),
             **{name: (item.summary or {}).get(name) for name in facts}} for item in attempts]


def render_verdict(verdict: dict[str, Any]) -> str:
    results = [(item, "excused" if item["excuse"] else "red" if item["problems"] else "good")
               for item in verdict["attempts"]]
    rows = [f"| {item['campaign']} | {item['part']} | {item['attempt']} | {result} |" for item, result in results]
    return "\n".join([
        f"## Soak verdict: **{verdict['overall'].upper().replace('_', ' ')}**", "",
        *[f"- {text}" for text in (*verdict["reasons"], *verdict["missingProof"])], "",
        "| Campaign | Part | Attempt | Result |", "| --- | --- | --- | --- |", *rows, "",
        *[f"{text}\n" for text in verdict["notices"]]])
