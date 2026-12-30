#!/usr/bin/env python3
"""Release promise v2: admit a candidate from row receipts and recorded rulings only.

The candidate ID is the sha256 of the platform-lock.json bytes. A row passes only on a receipt that
names that ID, records an executed check set with zero failures, and reports observed identities equal
to the lock. Every trunk run that names the candidate counts for its producer workflow, and so does every failed
run of another candidate with the same server image or source: a failed one fails the row, unless attempt_rule.py allows the
one retry that followed it. A run that never began its work is listed and counts for nothing. A run whose receipt is missing, stubbed or
bound to another candidate satisfies nothing. A row in COMMIT_BOUND_ROWS is judged by the runs on the
candidate's own source commit, and by all of them. A waiver in the rulings
file can excuse one row for one candidate, never a row in NON_WAIVABLE.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "certification"))
from execution_order import AmbiguousOrder, instant, latest_execution  # noqa: E402
from sdk_baselines import SDK_COMPONENTS  # noqa: E402
import static_bundle  # noqa: E402
from attempt_rule import (  # noqa: E402
    HISTORY_LIMITS, UNKNOWN, Attempt, clean_attempt, counts_against, digests_in, not_counted, outcome)

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "certification" / "release-promise.v2.json"
RULINGS = ROOT / "certification" / "rulings.v1.json"
CONTRACT_SCHEMA = "honua.release-promise-contract/v2"
RECEIPT_SCHEMA = "honua.release-promise-receipt/v2"
REPORT_SCHEMA = "honua.release-promise-report/v2"
RULINGS_SCHEMA = "honua.release-rulings/v1"
ROW_IDS = (
    "install", "journey-installed", "clients-through-waf", "runs-itself", "live-regression", "exploratory",
    "full-ci", "cite", "aot-regression", "aot-soak", "security-regression", "agent-default-deny",
    "sdk-contract", "supply", "security-open-high",
)
NON_WAIVABLE = frozenset({
    "install", "journey-installed", "clients-through-waf", "live-regression", "exploratory", "security-open-high",
})
IDENTITIES = (
    "serverDigest", "installerSha", "templateSha256", "qualificationTemplateSha256",
    "consoleBundleSha256", "sdkVersions",
)
COMMIT_BOUND_ROWS = frozenset({"full-ci"})
NOT_RUN = "NOT RUN"
# ci.yml titles of runs that test part of a commit. A full run covers and cancels an affected run, never a deferred one.
PARTIAL_RUN_TITLES = ("CI affected ", "CI routed ")
AFFECTED_RUN_TITLE, DEFERRED_RUN_TITLE = "CI affected ", "CI affected deferred "
FULL_RUN_TITLE = "CI full "
PRODUCER_STATES = ("built", "planned")
UNREADABLE = "unreadable"
UNCHECKED_TESTERS = ("the workflows that test the server without writing a receipt are listed by hand, and the scheduled check "
                     "of that list has not passed")
MANIFEST_INPUT = "manifest-input"
SECURITY_SUMMARY_ROW = "security-open-high"
AGENT_DENIAL_ASSERTIONS = ("live", "allMutatingRoutesChecked", "proposalOnly", "agentIdentityAudited")
SECURITY_SUMMARY_ACTORS = frozenset({"mikemcdougall"})
SECURITY_SUMMARY_FIELDS = ("schema", "row", "candidateId", "executed", "checks", "status", "observedAt", "observed",
                           "openHighFindings")
TRUSTED_EVENTS = frozenset({"workflow_dispatch", "schedule", "repository_dispatch", "workflow_run"})
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
UNBOUND_VALUES = (None, "", "pending")


def candidate_id(lock_bytes: bytes) -> str:
    return "sha256:" + hashlib.sha256(lock_bytes).hexdigest()


def _is_tester(item: object) -> bool:
    if not isinstance(item, dict) or set(item) - {"jobs", "serverPins"} != {"repo", "workflow"}:
        return False
    jobs = item.get("jobs", ["every job"])
    return (isinstance(jobs, list) and bool(jobs) and all(isinstance(text, str) and text for text in [*jobs, item.get("serverPins", "none")])
            and bool(re.fullmatch(r"honua-io/[a-z0-9-]+", str(item["repo"])) and re.fullmatch(r"[a-z0-9-]+\.yml", str(item["workflow"]))))


def _are_testers(listed: object, workflows: list) -> bool:
    return (isinstance(listed, dict) and set(listed) <= set(workflows)
            and all(isinstance(items, list) and items and all(map(_is_tester, items)) for items in listed.values()))


def _row_problems(row: dict) -> list[str]:
    name = row.get("id")
    producer = row.get("producer")
    problems = []
    if not isinstance(producer, dict) or producer.get("state") not in PRODUCER_STATES:
        return [f"row {name}: producer state must be one of {list(PRODUCER_STATES)}"]
    if name == SECURITY_SUMMARY_ROW:
        if producer.get("source") != MANIFEST_INPUT or "workflows" in producer:
            problems.append(f"row {name}: must be a manifest input, not a workflow")
    else:
        workflows = producer.get("workflows")
        if not re.fullmatch(r"honua-io/[a-z0-9-]+", str(producer.get("repo", ""))):
            problems.append(f"row {name}: producer repo must be honua-io/<name>")
        if (not isinstance(workflows, list) or not workflows
                or any(not re.fullmatch(r"[a-z0-9-]+\.yml", str(item)) for item in workflows)):
            problems.append(f"row {name}: producer workflows must be a non-empty list of workflow files")
        elif not _are_testers(producer.get("alsoTestedBy", {}), workflows):
            problems.append(f"row {name}: alsoTestedBy must list, for a producer workflow, the repo, workflow and jobs that also test it")
    if row.get("receipt") != f"{name}.json":
        problems.append(f"row {name}: receipt must be {name}.json")
    observes = row.get("observes")
    if not isinstance(observes, list) or not observes or any(item not in IDENTITIES for item in observes):
        problems.append(f"row {name}: observes must list identities from {list(IDENTITIES)}")
    if row.get("required") != ["rc", "ga"]:
        problems.append(f"row {name}: every v2 row is required for rc and ga")
    if not str(row.get("criterion", "")).strip():
        problems.append(f"row {name}: criterion is required")
    return problems


def _not_tester_problems(listed: object) -> list[str]:
    if isinstance(listed, list) and all(isinstance(item, dict) and set(item) == {"repo", "workflow", "reason"}
                                        and all(isinstance(text, str) and text.strip() for text in item.values()) for item in listed):
        return []
    return ["release promise notTesters must list a repo, a workflow and the reason why it tests no candidate"]


def contract_problems(doc: object) -> list[str]:
    if not isinstance(doc, dict) or doc.get("schema") != CONTRACT_SCHEMA:
        return [f"release promise must declare schema {CONTRACT_SCHEMA}"]
    rows = doc.get("rows")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return ["release promise rows must be a list of objects"]
    problems = []
    if tuple(row.get("id") for row in rows) != ROW_IDS:
        problems.append(f"release promise rows must be exactly {list(ROW_IDS)} in order")
    if doc.get("receiptSchema") != RECEIPT_SCHEMA or doc.get("artifact") != "release-promise-receipts":
        problems.append("release promise must name the v2 receipt schema and the release-promise-receipts artifact")
    if type(doc.get("windowDays")) is not int or doc["windowDays"] <= 0:
        problems.append("release promise windowDays must be a positive integer")
    problems.extend(_not_tester_problems(doc.get("notTesters")))
    for row in rows:
        problems.extend(_row_problems(row))
    return problems


def load_contract(path: Path = CONTRACT) -> dict:
    doc = json.loads(path.read_text(encoding="utf-8"))
    problems = contract_problems(doc)
    if problems:
        raise ValueError("; ".join(problems))
    return doc


def _artifact(component: object, kind: str) -> dict:
    artifacts = component.get("artifacts") if isinstance(component, dict) else None
    found = [item for item in artifacts or [] if isinstance(item, dict) and item.get("kind") == kind]
    return found[0] if len(found) == 1 else {}


def _bound(value: object) -> object:
    return None if value in UNBOUND_VALUES else value


def _sdk_versions(components: dict) -> dict | None:
    versions = {artifact.get("coordinate"): artifact.get("version")
                for name in SDK_COMPONENTS
                for artifact in (components.get(name) or {}).get("artifacts") or []
                if isinstance(artifact, dict)}
    return versions if versions and all(versions.values()) else None


def lock_identities(lock: dict) -> dict:
    """The identities a receipt must observe, read from the lock; None where the lock binds nothing."""
    components = lock.get("components") if isinstance(lock.get("components"), dict) else {}
    console = components.get("honua-console") or {}
    installer = lock.get("installer") if isinstance(lock.get("installer"), dict) else {}
    package = installer.get("package") if isinstance(installer.get("package"), dict) else {}
    qualification = (installer.get("qualificationPackage")
                     if isinstance(installer.get("qualificationPackage"), dict) else {})
    template_sha = _bound(package.get("templateSha256"))
    qualification_sha = _bound(qualification.get("templateSha256"))
    if template_sha is not None and qualification_sha == template_sha:
        qualification_sha = None
    return {
        "serverDigest": _bound(_artifact(components.get("honua-server"), "image").get("digest")),
        "installerSha": _bound(installer.get("revision")),
        "templateSha256": template_sha,
        "qualificationTemplateSha256": qualification_sha,
        "consoleBundleSha256": _bound(_artifact(console, static_bundle.KIND).get("sha256")),
        "sdkVersions": _sdk_versions(components),
    }


@dataclass(frozen=True)
class Candidate:
    """The candidate under admission: its ID and the identities its lock binds."""
    id: str
    identities: dict
    server_sha: str | None

    @classmethod
    def from_lock(cls, lock_bytes: bytes) -> "Candidate":
        lock = json.loads(lock_bytes)
        if not isinstance(lock, dict):
            raise ValueError("platform lock must be a JSON object")
        server = (lock.get("components") or {}).get("honua-server") or {}
        return cls(candidate_id(lock_bytes), lock_identities(lock), (server.get("source") or {}).get("revision"))


def _identity_problem(observed: object, row: dict, candidate: Candidate) -> str | None:
    if not isinstance(observed, dict):
        return "receipt records no observed identities"
    for name in row["observes"]:
        if candidate.identities.get(name) is None:
            return f"the lock binds no {name}"
        if name not in observed:
            return f"receipt does not observe {name}"
    for name in IDENTITIES:
        if name in observed and observed[name] != candidate.identities.get(name):
            return f"observed {name} differs from the lock"
    return None


def _checks_problem(checks: object) -> str | None:
    if not isinstance(checks, dict):
        return "receipt records no check counts"
    total, failed = checks.get("total"), checks.get("failed")
    if type(total) is not int or total <= 0:
        return "receipt records no executed checks"
    if type(failed) is not int or not 0 <= failed <= total:
        return "receipt failed-check count is invalid"
    if failed:
        return f"{failed} of {total} checks failed"
    return None


def receipt_problem(doc: object, row: dict, candidate: Candidate) -> str | None:
    """Why this receipt does not pass the row for this candidate, or None when it does."""
    if not isinstance(doc, dict):
        return "no receipt"
    if doc.get("schema") != RECEIPT_SCHEMA or doc.get("row") != row["id"]:
        return f"receipt is not a {RECEIPT_SCHEMA} receipt for {row['id']}"
    if doc.get("candidateId") != candidate.id:
        return "receipt names another candidate"
    if doc.get("executed") is not True:
        return "receipt does not record executed: true"
    problem = _checks_problem(doc.get("checks"))
    if problem:
        return problem
    if doc.get("status") != "pass":
        return f"receipt status is {doc.get('status')!r}"
    problem = _identity_problem(doc.get("observed"), row, candidate)
    if problem:
        return problem
    if row["id"] == SECURITY_SUMMARY_ROW and (type(doc.get("openHighFindings")) is not int
                                               or doc["openHighFindings"] != 0):
        return "open high findings are not zero"
    return None


@dataclass(frozen=True)
class Admission:
    """What every row is judged against: the candidate, the window ending now, and the recorded rulings."""
    candidate: Candidate
    now: dt.datetime
    window: dt.timedelta
    rulings: dict = field(default_factory=lambda: {"schema": RULINGS_SCHEMA, "waivers": []})
    blocking_limits: tuple[str, ...] = (UNCHECKED_TESTERS,)


@dataclass(frozen=True)
class WorkflowRuns:
    repo: str
    workflow: str
    runs: list | None       # None: the run history could not be read back to the re-run horizon


def _named_candidates(run: dict) -> set[str]:
    receipt = run.get("receipt")
    named = set(digests_in(run.get("display_title")))
    if isinstance(receipt, dict) and isinstance(receipt.get("candidateId"), str):
        named.add(receipt["candidateId"])
    return named


def is_trusted_trunk_run(run: dict, repo: str, workflow: str) -> bool:
    return (run.get("head_branch") == "trunk" and (run.get("head_repository") or {}).get("full_name") == repo
            and run.get("event") in TRUSTED_EVENTS and run.get("path") == f".github/workflows/{workflow}")


def _attempt_problem(run: dict, row: dict, produced: WorkflowRuns, candidate: Candidate) -> str | None:
    """Why this run did not pass the row for the candidate, however long ago it ran."""
    started, ended = instant(run.get("run_started_at")), instant(run.get("updated_at"))
    if run.get("status") != "completed" or not is_trusted_trunk_run(run, produced.repo, produced.workflow):
        return "run is not a completed trusted trunk run of the producer"
    if run.get("conclusion") != "success":
        return f"run conclusion {run.get('conclusion')}"
    if any(end != "success" for end in run.get("earlier_conclusions", ())):
        return "an earlier attempt of the run did not succeed"
    observed = instant((run.get("receipt") or {}).get("observedAt"))
    if started is None or ended is None or observed is None or not started <= observed <= ended:
        return "receipt observedAt is not inside its run"
    return receipt_problem(run.get("receipt"), row, candidate)


def _is_fresh(run: dict, admission: Admission) -> bool:
    ended = instant(run.get("updated_at"))
    return ended is not None and ended >= admission.now - admission.window


def _attempts_of(run: dict) -> list[dict]:
    return run.get("attempts") or [clean_attempt(run) | {"conclusion": run.get("conclusion")}]


def _judged_attempts(run: dict, problem: str | None) -> list[Attempt]:
    """Every attempt of a run that began. Only its latest one can be judged by its receipt, so `problem` is that one's."""
    *earlier, latest = _attempts_of(run)
    ended = [(attempt, None if attempt["conclusion"] == "success" else f"run conclusion {attempt['conclusion']}")
             for attempt in earlier]
    return [Attempt(str(attempt["run"]), found, attempt["fault"]) for attempt, found in [*ended, (latest, problem)]
            if not attempt["neverBegan"]]


def _names(run: dict, candidate: Candidate) -> bool:
    """Only a run whose title names the candidate can prove anything for it, so that its failures are found as well."""
    return run.get("head_branch") == "trunk" and candidate.id in digests_in(run.get("display_title"))


def _failed_for_the_same_server(run: dict, candidate: Candidate) -> bool:
    """Whether a finished run that does not name the candidate failed on its server, or on one nobody can name."""
    if _names(run, candidate) or run.get("head_branch") != "trunk" or run.get("status") != "completed":
        return False
    failed = run.get("conclusion") != "success" or (run.get("receipt") or {}).get("status", "pass") != "pass"
    return (failed or len(_attempts_of(run)) > 1) and counts_against(run.get("server"))


def _elsewhere(run: dict, candidate: Candidate) -> list[Attempt]:
    ended, received = run.get("conclusion"), (run.get("receipt") or {}).get("status", "pass")
    server = "a server nobody can determine" if run["server"] == UNKNOWN else "the same server image or source"
    failed = f"run conclusion {ended}" if ended != "success" else f"receipt status {received}" if received != "pass" else None
    problem = failed and f"{run.get('display_title')} failed with {server}: {failed}"
    return _judged_attempts(run, problem)


def _starts_later(run: dict, latest: dict) -> bool:
    started, decided = instant(run.get("run_started_at")), instant(latest.get("run_started_at"))
    return started is None or started >= decided


def _known_failures(produced: WorkflowRuns, candidate: Candidate) -> str:
    failed = [str(run.get("html_url")) for run in produced.runs if _failed_for_the_same_server(run, candidate)]
    return f", and these runs failed on its server or on one nobody can determine: {', '.join(failed)}" if failed else ""


def _workflow_attempts(row: dict, produced: WorkflowRuns, admission: Admission) -> tuple[str | None, dict, list[Attempt]]:
    """Why the producer proves nothing whatever its attempts say, the run that decides, and every attempt in order."""
    candidate, workflow = admission.candidate, produced.workflow
    naming = [run for run in produced.runs if _names(run, candidate)]
    begun = [run for run in naming if not _attempts_of(run)[-1]["neverBegan"]]
    if not begun:
        return f"{workflow}: no run names this candidate{_known_failures(produced, candidate)}", {}, []
    try:
        latest = latest_execution(begun)
    except AmbiguousOrder as exc:
        return f"{workflow}: {exc}", {}, []
    others = [(run, _judged_attempts(run, _attempt_problem(run, row, produced, candidate)))
              for run in naming if run is not latest]
    others += [(run, _elsewhere(run, candidate)) for run in produced.runs if _failed_for_the_same_server(run, candidate)]
    before = [attempt for run, attempts in others if not _starts_later(run, latest) for attempt in attempts]
    after = [attempt for run, attempts in others if _starts_later(run, latest) for attempt in attempts if attempt.problem]
    own = _judged_attempts(latest, _attempt_problem(latest, row, produced, candidate))
    stale = None if _is_fresh(latest, admission) else f"{workflow}: run is outside the admission window"
    return stale, latest, [*before, *own, *after]


def _commit_bound_problem(row: dict, produced: WorkflowRuns, admission: Admission) -> tuple[str | None, dict]:
    """Why the newest of these runs on the candidate's commit does not prove the row. No retry is allowed here."""
    try:
        latest = latest_execution(produced.runs)
    except AmbiguousOrder as exc:
        return f"{produced.workflow}: {exc}", {}
    problem = next(filter(None, (_attempt_problem(run, row, produced, admission.candidate) for run in produced.runs)), None)
    problem = problem or (None if _is_fresh(latest, admission) else "run is outside the admission window")
    return (f"{produced.workflow}: {problem}" if problem else None), latest


def _why_not_counted(run: dict, candidate: Candidate, first: dt.datetime | None) -> str | None:
    if run.get("status") != "completed" or run.get("conclusion") == "success":
        return None
    if run.get("head_branch") != "trunk":
        return f"it ran on {run.get('head_branch')}, not trunk" if run.get("server") else None
    started = instant(run.get("run_started_at"))
    is_later_dispatch = run.get("event") == "workflow_dispatch" and first is not None and started is not None and started > first
    named = run.get("server") or digests_in(run.get("display_title"))
    return "it names no candidate" if is_later_dispatch and not named else None


def _not_counted(runs: list[dict], candidate: Candidate) -> list[dict]:
    """The runs that say nothing about the candidate's server although a reader might expect it, each with the reason."""
    starts = [instant(run.get("run_started_at")) for run in runs if _names(run, candidate)]
    first = min(filter(None, starts), default=None)
    ignored = [_attempts_of(run)[-1] | {"neverBegan": reason} for run in runs
               if (reason := _why_not_counted(run, candidate, first))]
    return not_counted([*(attempt for run in runs for attempt in run.get("attempts", ())), *ignored])


def is_partial(run: dict) -> bool:
    return str(run.get("display_title") or "").startswith(PARTIAL_RUN_TITLES)


def was_cancelled_as_affected(run: dict) -> bool:
    title = str(run.get("display_title") or "")
    return (run.get("conclusion") == "cancelled" and title.startswith(AFFECTED_RUN_TITLE)
            and not title.startswith(DEFERRED_RUN_TITLE))


def _is_superseded(run: dict) -> bool:
    """A cancelled affected run in which nothing failed. A timeout cancels a run too, but fails its CI Gate."""
    return (was_cancelled_as_affected(run) and run.get("failed_jobs") == []
            and all(end == "cancelled" for end in run.get("earlier_conclusions", ())))


def runs_on_commit(runs: list[dict], commit: str) -> list[dict]:
    """The runs that say something about the commit: every run on it, except an affected run a full run replaced."""
    return [run for run in runs if run.get("head_sha") == commit and not _is_superseded(run)]


def commit_run_problem(run: dict) -> str | None:
    """Why this run, in any of its attempts, does not count as a pass of its commit."""
    if run.get("status") != "completed":
        return f"run {run.get('id')} on the candidate commit has not finished"
    unsuccessful = [str(end) for end in (*run.get("earlier_conclusions", ()), run.get("conclusion")) if end != "success"]
    return f"run {run.get('id')} on the candidate commit ended {unsuccessful[0]}" if unsuccessful else None


def _commit_row(row: dict, produced: WorkflowRuns, admission: Admission) -> dict:
    """The verdict of a commit-bound row: one unsuccessful run on the commit fails it, whatever ran after."""
    commit = admission.candidate.server_sha
    if not SHA_RE.fullmatch(str(commit)):
        return {"reason": "the lock binds no server source commit"}
    if produced.runs is None:
        return {"reason": f"{produced.workflow}: run history is incomplete"}
    related = runs_on_commit(produced.runs, commit)
    if problems := [problem for problem in map(commit_run_problem, related) if problem]:
        return {"reason": f"{produced.workflow}: {problems[0]}"}
    full = [run for run in related if not is_partial(run)]
    naming = [run for run in full if admission.candidate.id in _named_candidates(run)]
    if not naming:
        seen = "a full run passed on the candidate commit but names no receipt for this candidate" if full \
            else "no full run on the candidate commit"
        return {"status": NOT_RUN, "reason": f"{produced.workflow}: {seen}"}
    problem, run = _commit_bound_problem(row, WorkflowRuns(produced.repo, produced.workflow, naming), admission)
    return {"reason": problem} if problem else {"status": "PASS", "reason": "pass", "runs": [run.get("html_url")]}


def _receipt_sha256(receipt: dict) -> str:
    return hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _manifest_input_verdict(row: dict, supplied: dict | None, admission: Admission) -> str | None:
    if not supplied:
        return "no manifest input supplied"
    if supplied.get("actor") not in SECURITY_SUMMARY_ACTORS:
        return "manifest input actor is not trusted"
    receipt = supplied.get("receipt")
    observed = instant((receipt or {}).get("observedAt")) if isinstance(receipt, dict) else None
    if observed is None or not admission.now - admission.window <= observed <= admission.now:
        return "manifest input observedAt is outside the admission window"
    return receipt_problem(receipt, row, admission.candidate)


def evaluate_row(row: dict, record: dict, admission: Admission) -> dict:
    result = {"id": row["id"], "group": row["group"], "status": "FAIL"}
    producer = row["producer"]
    if producer["state"] != "built":
        return {**result, "reason": "producer is not built yet"}
    if producer.get("source") == MANIFEST_INPUT:
        supplied = record.get(MANIFEST_INPUT)
        problem = _manifest_input_verdict(row, supplied, admission)
        if problem:
            return {**result, "reason": problem}
        receipt = supplied["receipt"]
        return {**result, "status": "PASS", "reason": "pass", "observedAt": receipt["observedAt"],
                "actor": supplied["actor"], "summarySha256": _receipt_sha256(receipt),
                "receipt": {name: receipt[name] for name in SECURITY_SUMMARY_FIELDS if name in receipt}}
    if UNREADABLE in record:
        return {**result, "reason": f"its runs could not be read: {record[UNREADABLE]}"}
    if row["id"] in COMMIT_BOUND_ROWS:
        [workflow] = producer["workflows"]
        return result | _commit_row(row, WorkflowRuns(producer["repo"], workflow, record.get(workflow, [])), admission)
    return result | _producer_row(row, record, admission)


def _producer_row(row: dict, record: dict, admission: Admission) -> dict:
    """All attempts of all the row's workflows answer for one case, so together they have one retry."""
    producer = row["producer"]
    found = {workflow: record.get(workflow) or {"runs": [], "gaps": []} for workflow in producer["workflows"]}
    ignored = {"notCounted": [run for history in found.values() 
                              for run in [*_not_counted(history["runs"], admission.candidate), *history.get("notCounted", ())]]}
    problems = [f"{workflow}: {gap}" for workflow, history in found.items() for gap in history["gaps"]]
    decided, attempts = [], []
    for workflow, history in found.items():
        problem, run, tried = _workflow_attempts(row, WorkflowRuns(producer["repo"], workflow, history["runs"]), admission)
        judged = outcome(tried)
        problems += [f"{workflow}: {judged.problem}"] if judged.problem else [problem] if problem else []
        attempts += [attempt for attempt in tried if attempt.problem]
        decided.append((workflow, run, judged.retry))
    if not problems and len(attempts) > 1:
        problems = [str(outcome(attempts).problem)]
    if problems:
        return {"reason": "; ".join(problems), **ignored}
    return {"status": "PASS", "reason": "pass", "runs": [run["html_url"] for _, run, _ in decided],
            "receipts": [{"workflow": workflow, "runId": run.get("id"), "observedAt": run["receipt"]["observedAt"],
                          "receiptSha256": f"sha256:{_receipt_sha256(run['receipt'])}"} for workflow, run, _ in decided],
            "retries": [{"workflow": workflow, **retry} for workflow, _, retry in decided if retry], **ignored}


def _waiver_problems(index: int, waiver: object, row_ids: set) -> list[str]:
    where = f"rulings waivers[{index}]"
    if not isinstance(waiver, dict) or set(waiver) != {"row", "candidateId", "reason", "ruledOn"}:
        return [f"{where}: must have exactly row, candidateId, reason and ruledOn"]
    problems = []
    if waiver["row"] not in row_ids:
        problems.append(f"{where}: row {waiver['row']!r} is not a release promise row")
    elif waiver["row"] in NON_WAIVABLE:
        problems.append(f"{where}: row {waiver['row']} cannot be waived")
    if not isinstance(waiver["candidateId"], str) or not DIGEST_RE.fullmatch(waiver["candidateId"]):
        problems.append(f"{where}: candidateId must be sha256:<64 hex>")
    if not isinstance(waiver["reason"], str) or not waiver["reason"].strip():
        problems.append(f"{where}: reason is required")
    try:
        dt.date.fromisoformat(str(waiver["ruledOn"]))
    except ValueError:
        problems.append(f"{where}: ruledOn must be an ISO date")
    return problems


def rulings_problems(doc: object, row_ids: tuple = ROW_IDS) -> list[str]:
    if not isinstance(doc, dict) or doc.get("schema") != RULINGS_SCHEMA or not isinstance(doc.get("waivers"), list):
        return [f"rulings must declare schema {RULINGS_SCHEMA} and a waivers list"]
    problems = [problem for index, waiver in enumerate(doc["waivers"])
                for problem in _waiver_problems(index, waiver, set(row_ids))]
    keys = [(w.get("row"), w.get("candidateId")) for w in doc["waivers"] if isinstance(w, dict)]
    if len(keys) != len(set(keys)):
        problems.append("rulings: a row and candidate may be waived only once")
    return problems


def _apply_rulings(rows: list[dict], rulings: dict, candidate: Candidate) -> tuple[list[dict], list[dict]]:
    """Rows with valid waivers for this candidate marked WAIVED, and the waivers refused for it."""
    waivers = [w for w in rulings.get("waivers") or [] if isinstance(w, dict) and w.get("candidateId") == candidate.id]
    refused = []
    by_row = {}
    for index, waiver in enumerate(waivers):
        problems = _waiver_problems(index, waiver, set(ROW_IDS))
        if problems:
            refused.append({**waiver, "refused": "; ".join(problems)})
        else:
            by_row[waiver["row"]] = waiver
    marked = [{**row, "status": "WAIVED", "waiver": by_row[row["id"]]}
              if row["status"] != "PASS" and row["id"] in by_row else row for row in rows]
    return marked, refused


def evaluate(contract: dict, records: dict, admission: Admission) -> dict:
    """The admission report for one candidate. Admissible only when every row passes or is validly waived."""
    rows = [evaluate_row(row, records.get(row["id"]) or {}, admission) for row in contract["rows"]]
    rows, refused = _apply_rulings(rows, admission.rulings, admission.candidate)
    red = [row["id"] for row in rows if row["status"] not in ("PASS", "WAIVED")]
    return {
        "schema": REPORT_SCHEMA,
        "candidateId": admission.candidate.id,
        "evaluatedAt": admission.now.replace(microsecond=0).isoformat(),
        "admissible": not red and not refused and not admission.blocking_limits,
        "red": red,
        "rows": rows,
        "limits": list(HISTORY_LIMITS),
        "blockingLimits": list(admission.blocking_limits),
        "waivers": [row["waiver"] for row in rows if row["status"] == "WAIVED"],
        "refusedWaivers": refused,
    }


def render_markdown(report: dict) -> str:
    lines = [f"Candidate `{report['candidateId']}`. Admissible: **{'yes' if report['admissible'] else 'no'}**", "",
             "| Row | Status | Reason |", "|---|---|---|"]
    lines += [f"| `{row['id']}` | {row['status']} | {row.get('reason', '')} |" for row in report["rows"]]
    for row in report["rows"]:
        lines += [f"\nRetried `{row['id']}`: {retry['failedRun']} failed ({retry['problem']}; {retry['fault']}), then "
                  f"{retry['retryRun']} passed" for retry in row.get("retries", ())]
    for row in report["rows"]:
        lines += [f"\nNot counted for `{row['id']}`: {run['run']} by {run['actor']}, {run['reason']}"
                  for run in row.get("notCounted", ())]
    for waiver in report["waivers"]:
        lines.append(f"\nWaived `{waiver['row']}` (ruled {waiver['ruledOn']}): {waiver['reason']}")
    for waiver in report["refusedWaivers"]:
        lines.append(f"\nRefused waiver for `{waiver.get('row')}`: {waiver['refused']}")
    lines += [f"\nBlocking limit, no candidate can be admitted: {limit}." for limit in report["blockingLimits"]]
    lines += [f"\nLimit: {limit}" for limit in report["limits"]]
    return "\n".join(lines) + "\n"
