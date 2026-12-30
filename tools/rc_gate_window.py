#!/usr/bin/env python3
"""rc admission: evaluate release promise v2 for one candidate from row receipts only.

The candidate is its platform-lock.json; the file's sha256 is the candidate ID. Each built row's producer
workflows are read from trunk history. Every run that names the candidate counts, every failed run on its server
image counts too, and the newest, inside the
window, passes only with a receipt that carries the candidate ID, executed: true, a non-zero check count with no
failures, and observed identities equal to the lock (tools/release_promise_v2.py). A waiver recorded in
certification/rulings.v1.json can excuse one waivable row for one candidate.

The train-gate evaluation below (evaluate, matches_candidate and their helpers) serves the tools that
import its helpers; main() does not call it.

Usage:
  GH_TOKEN=... python3 tools/rc_gate_window.py --platform-lock-file platform-lock.json \\
      --out gate-window.json --markdown gate-window.md --enforce
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import functools
import http.client
import io
import itertools
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "certification"))
from execution_order import AmbiguousOrder, contenders, instant  # noqa: E402
import release_promise_v2 as promise  # noqa: E402
from retry_rule import unstarted_job_fault  # noqa: E402
import run_history  # noqa: E402

API = "https://api.github.com"
SHA_RE_TEXT = r"[0-9a-f]{40}"
DIGEST_RE_TEXT = r"sha256:[0-9a-f]{64}"

RELEASE_TRAIN = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release-train.yml"
_GATE_CALL = re.compile(r"(?:\./|honua-io/honua-release/)\.github/workflows/([\w.-]+\.yml)(?:@[0-9a-f]{40})?")


def train_gates(train: Path = RELEASE_TRAIN) -> tuple[str, ...]:
    """Every reusable gate workflow release-train.yml calls, local or pinned to a honua-release commit."""
    jobs = (yaml.safe_load(train.read_text(encoding="utf-8")) or {}).get("jobs") or {}
    gates = []
    for job, spec in jobs.items():
        uses = spec.get("uses") if isinstance(spec, dict) else None
        if uses is None:
            continue
        match = _GATE_CALL.fullmatch(str(uses).strip())
        if not match:
            raise ValueError(f"release-train job {job} calls {uses}, which is not a honua-release gate workflow")
        gates.append(match.group(1))
    return tuple(dict.fromkeys(gates))


TRAIN_GATES: tuple[str, ...] = train_gates()
AI_GATES: tuple[str, ...] = (
    "gate-agent-e2e.yml",
    "terminal-model-canary.yml",
)
# Operator triage 2026-10-22 (release#376): these gates are deferred to GA. They are reported, never
# required, for rc.N. capacity-soak needs a producer bundle the nightly cannot yet mint; rollback-
# certification needs a signed lock.
# gate-upgrade is not required for rc.N. 2026.1-rc.1 was never
# announced, so no customer upgrades from it. gate-upgrade (and with it the rc upgrade/rollback leg) stays a
# GA gate: it is still dispatchable, runs on its schedule and is reported here, never required for rc.
GA_DEFERRED: tuple[str, ...] = (
    "capacity-soak.yml",
    "rollback-certification.yml",
    "gate-upgrade.yml",
)
PROTOCOL_GATE = "protocol-certification-candidate.yml"
LAUNCH_STACK_GATE = "gate-launch-stack.yml"
RUNS_ITSELF_GATE = "gate-runs-itself.yml"
SECURITY_REGRESSION_GATE = "gate-security-regression.yml"
_ADMISSION_WORKFLOWS = {
    "gate-protocol-certification.yml": PROTOCOL_GATE,
}
ADMISSION_GATES = tuple(_ADMISSION_WORKFLOWS.get(gate, gate) for gate in TRAIN_GATES)
GA_ONLY_GATES = (PROTOCOL_GATE,)
# AI gates remain reported as Preview evidence and are advisory for RC admission.
RC_ADVISORY: tuple[str, ...] = AI_GATES
PROMISE_GATE = "gate-release-promise.yml"
RC_GATES: tuple[str, ...] = tuple(g for g in ADMISSION_GATES if g not in GA_DEFERRED + GA_ONLY_GATES) + (
    SECURITY_REGRESSION_GATE,
    PROMISE_GATE,
)

# Workflows whose uploaded report or receipt can carry the honua-server image digest, the honua-server
# source SHA, and the platform-lock digest.
# gate-upgrade.yml writes runtimeIdentity (imageDigest, sourceRevision, platformLockDigest).
# terminal-model-canary.yml writes serverImage.digest, serverImage.sourceSha, and lockDigest.
CANDIDATE_BOUND_GATES: frozenset[str] = frozenset({
    LAUNCH_STACK_GATE,
    RUNS_ITSELF_GATE,
    SECURITY_REGRESSION_GATE,
    PROMISE_GATE,
    PROTOCOL_GATE,
    "gate-upgrade.yml",
    "terminal-model-canary.yml",
})
# Gates with no receipt that names the honua-server digest, source SHA, and platform lock together.
# They are not silently green and they are not an automatic failure. A pass is manifest-pin bound
# and is recorded with that weaker label. The text says what receipt is missing.
MANIFEST_PIN_PASS = "pass (manifest-pin bound, no receipt)"
UNBOUND_GATE_LIMITATIONS: dict[str, str] = {
    "manifest-validate.yml":
        "validates this repository's manifests and pins; it publishes no honua-server digest, source SHA, or platform-lock receipt",
    "gate-build-test.yml":
        "records component build results; its gate report does not bind the honua-server image digest, source SHA, and platform lock",
    "gate-artifact-consume.yml":
        "consumes published artifacts without a receipt that names the honua-server digest, source SHA, and platform lock together",
    "e2e-local-docker.yml":
        "local-docker gate-report.json records scenario status only; it does not bind the honua-server digest, source SHA, and platform lock",
    "certification.yml":
        "assembles a status gate-report; that report does not name the honua-server digest, source SHA, and platform lock",
    "gate-security.yml":
        "security gate report has no candidate-bound honua-server digest, source SHA, and platform-lock receipt",
    "gate-contract.yml":
        "contract gate report records API decisions, not the honua-server digest, source SHA, and platform lock",
    "gate-contract-live.yml":
        "live contract report is not bound to the honua-server digest, source SHA, and platform lock",
    "gate-sbom.yml":
        "reads a lock while generating SBOMs; the uploaded gate report does not bind the honua-server digest, source SHA, and platform-lock digest together",
    "gate-observability.yml":
        "compares a live deploymentRevision with the manifest SHA; it does not publish the image digest and platform-lock digest with that SHA",
    "gate-docs.yml":
        "docs gate does not publish a honua-server digest, source SHA, and platform-lock receipt",
    "rollback-certification.yml":
        "GA-deferred; its receipt is not read as an rc candidate binding of digest, source SHA, and platform lock",
    "gate-evidence.yml":
        "evidence gate report does not name the honua-server digest, source SHA, and platform lock",
    "gate-dr.yml":
        "DR drill report does not bind the honua-server digest, source SHA, and platform lock",
    "capacity-soak.yml":
        "GA-deferred; it does not publish a candidate-bound honua-server digest, source SHA, and platform-lock receipt",
    "gate-executable-docs.yml":
        "executable-docs gate does not publish a honua-server digest, source SHA, and platform-lock receipt",
    "terminal-journey-contract.yml":
        "journey contract check is a schema test; it publishes no candidate receipt",
    "gate-installed-clients.yml":
        "installed-client gate report does not bind the honua-server digest, source SHA, and platform lock",
    "gate-agent-e2e.yml":
        "Preview evidence only; the agent e2e gate report is not a receipt of the honua-server digest, source SHA, and platform lock",
}

_SHA_KEYS = {"sourceSha", "sourceRevision", "deploymentRevision", "serverSha"}
_DIGEST_KEYS = {"imageDigest", "serverDigest"}
_DIGEST_PARENTS = {"honua-server", "serverImage", "runtimeIdentity"}
_LOCK_KEYS = {"lockDigest", "platformLockDigest", "platformLock", "candidateLockDigest"}
_FAIL_STATUSES = {"fail", "failed", "failure"}
# "canary" covers terminal-model-canary-local-docker-<attempt>, whose name has none of the others.
_ARTIFACT_HINTS = ("report", "receipt", "evidence", "identity", "lock", "canary", "aggregate")
_NESTED_IDENTITY = ("runtimeIdentity", "serverImage", "honua-server", "candidate")


@dataclass(frozen=True)
class Candidate:
    server_sha: str
    server_digest: str
    platform_lock: str


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "honua-release rc_gate_window",
    }


class _NoCrossHostAuth(urllib.request.HTTPRedirectHandler):
    """GitHub artifact downloads redirect to blob storage. That host rejects the GitHub bearer token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(req.full_url).netloc != urllib.parse.urlparse(newurl).netloc:
            new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_NoCrossHostAuth)


_READ_ATTEMPTS = 4


def _is_transient(error: Exception) -> bool:
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= HTTPStatus.INTERNAL_SERVER_ERROR
    return isinstance(error, (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError))


def _read_with_retry(url: str, token: str, reader):
    req = urllib.request.Request(url, headers=_headers(token))
    for attempt in itertools.count(1):
        try:
            with _OPENER.open(req, timeout=60) as resp:  # noqa: S310 (api.github.com, redirects stripped of the token)
                return reader(resp)
        except (OSError, http.client.HTTPException) as error:
            if attempt == _READ_ATTEMPTS or not _is_transient(error):
                raise
            time.sleep(2 ** attempt)


def _get(url: str, token: str) -> dict:
    """One API answer. A server error or a broken transfer is asked again; any other refusal is final."""
    return _read_with_retry(url, token, json.load)


def _get_bytes(url: str, token: str, limit: int) -> bytes:
    return _read_with_retry(url, token, lambda resp: resp.read(limit))


def normalize_sha(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if len(text) == 40 and all(c in "0123456789abcdef" for c in text):
        return text
    return None


def normalize_digest(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    hexpart = text[7:] if text.startswith("sha256:") else text
    if len(hexpart) == 64 and all(c in "0123456789abcdef" for c in hexpart):
        return "sha256:" + hexpart
    return None


def _scalars(obj: dict, parent: str = "") -> tuple[set[str], set[str], set[str]]:
    """Identity values held directly by this object, not by a nested object."""
    shas: set[str] = set()
    digests: set[str] = set()
    locks: set[str] = set()
    for key, value in obj.items():
        if isinstance(value, (dict, list)):
            continue
        if key in _SHA_KEYS or (key == "sha" and parent == "honua-server"):
            sha = normalize_sha(value)
            if sha:
                shas.add(sha)
        if key in _DIGEST_KEYS or (key == "digest" and parent in _DIGEST_PARENTS):
            digest = normalize_digest(value)
            if digest:
                digests.add(digest)
        if key in _LOCK_KEYS:
            lock = normalize_digest(value)
            if lock:
                locks.add(lock)
    return shas, digests, locks


def _bindings(subject: dict, extra_locks: set[str] | None = None) -> list[tuple[set[str], set[str], set[str]]]:
    """Coherent identities in one subject. SHA and digest come from the same object."""
    parent_shas, parent_digests, parent_locks = _scalars(subject)
    parent_locks = set(parent_locks)
    if extra_locks:
        parent_locks.update(extra_locks)
    found: list[tuple[set[str], set[str], set[str]]] = []
    if parent_shas and parent_digests and parent_locks:
        found.append((parent_shas, parent_digests, parent_locks))
    for key in _NESTED_IDENTITY:
        child = subject.get(key)
        if not isinstance(child, dict):
            continue
        child_shas, child_digests, child_locks = _scalars(child, key)
        if not (child_shas and child_digests):
            continue
        if child_locks:
            found.append((child_shas, child_digests, child_locks))
        elif parent_locks and not parent_shas and not parent_digests:
            # A canary receipt puts lockDigest beside serverImage, which holds the SHA and digest.
            found.append((child_shas, child_digests, parent_locks))
    return found


def matches_candidate(doc: object, candidate: Candidate) -> bool:
    """True when one coherent identity in this document is the candidate.

    An upgrade receipt (``phases.candidate``) contributes only that phase. The install and rollback
    phases name the previous build; mixing them with the candidate would certify the wrong one.
    """
    if not isinstance(doc, dict):
        return False
    phases = doc.get("phases")
    if isinstance(phases, dict) and isinstance(phases.get("candidate"), dict):
        extra: set[str] = set()
        lock = normalize_digest(doc.get("candidateLockDigest"))
        if lock:
            extra.add(lock)
        subjects = [(phases["candidate"], extra)]
    else:
        subjects = [(doc, set())]
    for subject, extra in subjects:
        for shas, digests, locks in _bindings(subject, extra):
            if (candidate.server_sha in shas and candidate.server_digest in digests
                    and candidate.platform_lock in locks):
                return True
    return False


def artifact_carries_evidence(name: str) -> bool:
    """True when a workflow artifact is a report, receipt, or the local canary bundle."""
    lowered = name.lower()
    return any(hint in lowered for hint in _ARTIFACT_HINTS)


def is_diagnostic(doc: object) -> bool:
    """A certifying:false report, or a focused/partial target, is not a certifying run."""
    if not isinstance(doc, dict):
        return False
    if "certifying" in doc and doc.get("certifying") is not True:
        return True
    if "certifyingScope" in doc and doc.get("certifyingScope") is not True:
        return True
    scope = doc.get("requestedScope")
    if isinstance(scope, dict):
        if scope.get("target") not in (None, "", "all"):
            return True
    return False


def _report_status(doc: dict) -> str | None:
    for key in ("status", "overallStatus"):
        value = doc.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return None


def _documents(run: dict) -> list[dict]:
    docs: list[dict] = []
    report = run.get("report")
    if isinstance(report, dict):
        docs.append(report)
    extra = run.get("reports")
    if isinstance(extra, list):
        docs.extend(item for item in extra if isinstance(item, dict))
    return docs


def _title_bound_without_receipt(run, candidate, gate):
    prefixes = {PROTOCOL_GATE: "Protocol certification ", PROMISE_GATE: "Release promise "}
    return (gate in prefixes and run.get("display_title") == prefixes[gate] + candidate.platform_lock
            and not any(matches_candidate(doc, candidate) for doc in _documents(run)))


def _classify(run: dict, candidate: Candidate, gate: str = "") -> str:
    """'qualifying', 'superseding', or 'unrelated' for one completed run."""
    if run.get("status") not in (None, "completed"):
        return "unrelated"
    docs = _documents(run)
    if _title_bound_without_receipt(run, candidate, gate):
        return "superseding"
    bound = [doc for doc in docs if matches_candidate(doc, candidate)]
    if not bound:
        return "unrelated"
    # The pass must be on a document that names the candidate, and any other status a bound document states
    # wins over it. A bound document stating no status is evidence, not a verdict. A diagnostic document, a
    # failed status anywhere, or a non-success conclusion also invalidates the run.
    bound_statuses = [_report_status(doc) for doc in bound]
    if (any(is_diagnostic(doc) for doc in docs) or run.get("conclusion") != "success"
            or any(_report_status(doc) in _FAIL_STATUSES for doc in docs)
            or any(status not in (None, "pass") for status in bound_statuses)
            or "pass" not in bound_statuses):
        return "superseding"
    return "qualifying"


def _json_documents(blob: bytes) -> list[dict]:
    """JSON objects stored in a GitHub Actions artifact zip. Never extracts to disk."""
    docs: list[dict] = []
    try:
        archive = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        return docs
    for info in archive.infolist():
        if info.is_dir() or not info.filename.lower().endswith(".json"):
            continue
        if info.file_size > 1_000_000:
            continue
        try:
            raw = archive.read(info)
            value = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError, zipfile.BadZipFile, OSError):
            continue
        if isinstance(value, dict):
            if value.get("schema") == "honua.ai-arc-trial/v1":
                value["_artifact_sha256"] = "sha256:" + hashlib.sha256(raw).hexdigest()
            docs.append(value)
        elif isinstance(value, list):
            docs.extend(item for item in value if isinstance(item, dict))
    return docs


def fetch_run_reports(repo: str, token: str, run_id: int) -> list[dict]:
    """Download report/receipt JSON from one completed run. Expired or huge artifacts are skipped."""
    url = f"{API}/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"
    artifacts = []
    for page in range(1, 11):
        try:
            data = _get(url + f"&page={page}", token)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return []
            raise
        batch = data.get("artifacts") or []
        artifacts.extend(batch)
        if len(batch) < 100:
            break
    docs: list[dict] = []
    for artifact in artifacts:
        if artifact.get("expired"):
            continue
        if not artifact_carries_evidence(str(artifact.get("name") or "")):
            continue
        size = artifact.get("size_in_bytes") or 0
        if not isinstance(size, int) or size > 25_000_000:
            continue
        blob = _get_bytes(f"{API}/repos/{repo}/actions/artifacts/{artifact['id']}/zip", token, 25_000_001)
        docs.extend(_json_documents(blob))
    return docs


# GitHub re-runs a workflow run only within 30 days of its creation, so a run dispatched up to that long before
# the window can still have executed inside it.
RERUN_HORIZON = dt.timedelta(days=30)
# GitHub returns at most 1,000 runs for one filtered listing, so a longer history is read as several
# listings, each ending at the oldest creation time the one before it reached.
_HISTORY_PAGES = 10
_PAGE_SIZE = 100
_HISTORY_LISTINGS = 10


def _completed_history(listing: str, token: str, horizon: dt.datetime) -> tuple[list[dict], bool]:
    """Completed runs of a workflow-runs `listing` URL created at or after `horizon`, newest dispatch first,
    and whether the list is complete."""
    found: dict[int, dict] = {}
    created_until = ""
    for _ in range(_HISTORY_LISTINGS):
        batch, complete = _listed_history(listing + created_until, token, horizon)
        unseen = {run.get("id"): run for run in batch if run.get("id") not in found}
        found.update(unseen)
        if complete:
            # A continued listing starts at a run already read, so an empty one was not answered.
            return list(found.values()), bool(batch) or not created_until
        created = [stamp for stamp in (run.get("created_at") for run in batch) if instant(stamp) is not None]
        if not unseen or not created:
            break
        created_until = "&created=" + urllib.parse.quote(f"<={min(created, key=instant)}")
    return list(found.values()), False


def _listed_history(listing: str, token: str, horizon: dt.datetime) -> tuple[list[dict], bool]:
    """The runs one listing returns back to `horizon`, and whether it reached that far.

    Only a listing stopped by GitHub's cap can be continued, so any other incomplete one returns no runs.
    """
    runs: list[dict] = []
    reported = 0
    for page in range(1, _HISTORY_PAGES + 1):
        try:
            answer = _get(f"{listing}&per_page={_PAGE_SIZE}&page={page}", token)
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.NOT_FOUND:
                return [], page == 1
            raise
        batch, total = answer.get("workflow_runs"), answer.get("total_count")
        if not isinstance(batch, list) or type(total) is not int:
            return [], False
        older = [run for run in batch if (instant(run.get("created_at")) or horizon) < horizon]
        runs.extend(run for run in batch if run not in older)
        if older:
            return runs, True
        reported = max(reported, total)
        if len(batch) < _PAGE_SIZE:
            short = len({run.get("id") for run in runs}) < reported
            return ([], False) if short else (runs, True)
    return runs, False


def fetch_gate_runs(repo: str, workflow: str, token: str, branch: str, *,
                    bound: bool, since: dt.datetime) -> dict:
    """Completed trunk runs back to the re-run horizon, and whether that history is complete.

    Every run that executed inside the window carries its reports for a bound gate, because only a run that
    names this candidate counts. A gate with no receipt carries the reports of the run that executed last and
    of any run overlapping it, so a diagnostic dispatch is visible.
    """
    listing = (f"{API}/repos/{repo}/actions/workflows/{urllib.parse.quote(workflow)}/runs?"
               + urllib.parse.urlencode({"branch": branch, "status": "completed"}))
    raws, complete = _completed_history(listing, token, since - RERUN_HORIZON)
    runs = [_slim(run) for run in raws]
    if not complete:
        return {"runs": runs, "complete": False}
    if bound:
        reported = [run for run in runs if (instant(run.get("updated_at")) or since) >= since]
    else:
        try:
            reported = contenders(runs) if runs else []
        except AmbiguousOrder:
            reported = []       # no deciding run, so the gate is red without a report
    for run in reported:
        run["reports"] = fetch_run_reports(repo, token, run.get("id"))
    return {"runs": runs, "complete": True}


def _slim(run: dict) -> dict:
    head = run.get("head_sha") or ""
    return {
        "id": run.get("id"),
        "html_url": run.get("html_url"),
        "created_at": run.get("created_at"),
        "run_started_at": run.get("run_started_at"),
        "updated_at": run.get("updated_at"),
        "run_attempt": run.get("run_attempt"),
        "conclusion": run.get("conclusion"),
        "status": run.get("status"),
        "event": run.get("event"),
        "head_branch": run.get("head_branch"),
        "head_repository": run.get("head_repository"),
        "actor": run.get("actor"),
        "triggering_actor": run.get("triggering_actor"),
        "path": run.get("path"),
        "display_title": run.get("display_title"),
        "head_sha": head if isinstance(head, str) else "",
        "report": None,
    }


def _blank_gate(name: str, advisory: tuple[str, ...]) -> dict:
    return {
        "verdict": "red",
        "reason": "",
        "last_green_at": None,
        "last_green_run": None,
        "last_green_build": None,
        "latest_run": None,
        "latest_conclusion": None,
        "advisory": name in advisory,
        "candidate_bound": name in CANDIDATE_BOUND_GATES,
        "limitation": None,
    }


@dataclass(frozen=True)
class Admission:
    """What every gate is judged against: the candidate, the window, the manifest pin time, and the gates that
    publish no candidate receipt (with what each one lacks)."""
    candidate: Candidate
    cutoff: dt.datetime
    days: float
    pin_at: dt.datetime | None
    unbound: dict[str, str]
    profile: str = "rc"


def _deciding(relevant: list[tuple[object, dict]]) -> tuple[object, dict]:
    """The (outcome, run) that executed last. Runs overlapping it must agree on the outcome, or the order
    that decides the gate is unknown and AmbiguousOrder is raised."""
    outcome = {id(run): kind for kind, run in relevant}
    found = contenders([run for _, run in relevant])
    if len({outcome[id(run)] for run in found}) > 1:
        raise AmbiguousOrder(f"runs {found[0].get('id')} and {found[1].get('id')} overlap with different "
                             "outcomes; execution order is ambiguous")
    return outcome[id(found[0])], found[0]


def _unbound_outcome(run: dict) -> bool:
    return run.get("conclusion") == "success" and not any(is_diagnostic(doc) for doc in _documents(run))


def _unbound_run_would_pass(run: dict, admission: Admission) -> bool:
    """True when this one run would itself be a manifest-pin pass. The newest run still decides."""
    created = instant(run.get("created_at"))
    return (created is not None and created > admission.pin_at and created >= admission.cutoff
            and _unbound_outcome(run))


def _unbound_verdict(rec: dict, note: str, admission: Admission) -> dict:
    """The run that executed last decides. An older green is never a fallback."""
    row = {"candidate_bound": False, "limitation": note}
    completed = [run for run in rec.get("runs") or [] if run.get("status") in (None, "completed")]
    if not completed:
        return {**row, "reason": "no completed trunk run"}
    try:
        _, run = _deciding([(_unbound_outcome(run), run) for run in completed])
    except AmbiguousOrder as exc:
        return {**row, "reason": f"the most recent completed run is unknown: {exc}"}
    row.update(latest_run=run.get("html_url"), latest_conclusion=run.get("conclusion"))
    if admission.pin_at is None:
        return {**row, "reason": "manifest pin commit was not found; a run cannot be proved to start after the pin"}
    created = instant(run.get("created_at"))
    older_green = any(_unbound_run_would_pass(older, admission) for older in completed if older is not run)
    superseding = " and supersedes an older green run" if older_green else ""
    if created is None:
        return {**row, "reason": "most recent completed run has no valid created_at"}
    if created <= admission.pin_at:
        return {**row, "reason": "most recent completed run started before the manifest pin"}
    if created < admission.cutoff:
        return {**row, "reason": f"most recent completed run {created.date()} is outside the {admission.days:g}-day window"}
    if any(is_diagnostic(doc) for doc in _documents(run)):
        return {**row, "reason": "most recent completed run is a diagnostic, focused, or partial run" + superseding}
    if run.get("conclusion") != "success":
        return {**row, "reason": f"most recent completed run conclusion {run.get('conclusion')}" + superseding}
    # Not the honua-server sha: this run has no receipt that names the candidate.
    return {**row, "verdict": "green", "reason": MANIFEST_PIN_PASS, "binding": "manifest-pin",
            "last_green_at": run.get("created_at"), "last_green_run": run.get("html_url"),
            "last_green_build": "manifest-pin"}


def _bound_verdict(name: str, rec: dict, admission: Admission) -> dict:
    """The candidate-bound run that executed last decides; a newer non-certifying run supersedes a green."""
    relevant = [(kind, run) for run in rec.get("runs") or []
                if (kind := _classify(run, admission.candidate, name)) != "unrelated"]
    if not relevant:
        return {"reason": "no completed run binds this candidate's honua-server digest, source SHA, and platform lock"}
    try:
        kind, run = _deciding(relevant)
    except AmbiguousOrder as exc:
        return {"reason": f"the most recent candidate-bound run is unknown: {exc}"}
    row = {"latest_run": run.get("html_url"), "latest_conclusion": run.get("conclusion")}
    created = instant(run.get("created_at"))
    if created is None:
        return {**row, "reason": "the most recent candidate-bound run has no valid created_at"}
    if created < admission.cutoff:
        return {**row, "reason": f"last candidate-bound run {created.date()} is outside the {admission.days:g}-day window"}
    if kind != "qualifying":
        why = "most recent candidate-bound run does not certify this candidate"
        if any(other_kind == "qualifying" for other_kind, other in relevant if other is not run):
            why += " and supersedes an older green run"
        if any(is_diagnostic(doc) for doc in _documents(run)):
            why += "; diagnostic or focused run"
        if run.get("conclusion") != "success":
            why += f"; conclusion {run.get('conclusion')}"
        return {**row, "reason": why}
    return {**row, "verdict": "green", "reason": f"candidate-bound pass on trunk {created.date()}",
            "last_green_at": run.get("created_at"), "last_green_run": run.get("html_url"),
            "last_green_build": admission.candidate.server_sha[:12],
            **({"outcomes": run["promise_outcomes"]} if "promise_outcomes" in run else {})}


def trusted_promise_actor(run: dict) -> str:
    """Return the triggering/actor login for a trusted trunk gate-release-promise run, or ''."""
    if not (run.get("status") == "completed" and run.get("head_branch") == "trunk"
            and run.get("event") in {"workflow_dispatch", "schedule", "repository_dispatch"}
            and run.get("path") == f".github/workflows/{PROMISE_GATE}"
            and isinstance(run.get("head_repository"), dict)
            and run["head_repository"].get("full_name") == "honua-io/honua-release"):
        return ""
    actor_obj = run.get("triggering_actor") or run.get("actor")
    return actor_obj.get("login", "") if isinstance(actor_obj, dict) else ""


def _promise_record(rec: dict, admission: Admission) -> dict:
    # Recheck row freshness at admission, not only when the aggregate was uploaded.
    from release_promise import report_valid

    now = admission.cutoff + dt.timedelta(days=admission.days)
    runs = []
    for run in rec.get("runs") or []:
        actor_login = trusted_promise_actor(run)
        docs = [doc for doc in _documents(run) if matches_candidate(doc, admission.candidate)
                and report_valid(doc, admission.profile, now, actor=actor_login)] if actor_login else []
        runs.append({**run, "promise_outcomes": docs[0]["outcomes"]} if len(docs) == 1
                    else {**run, "conclusion": "failure"})
    return {**rec, "runs": runs}


def _gate_verdict(name: str, rec: dict, admission: Admission) -> dict:
    receiptless = name in admission.unbound
    if rec.get("complete") is False:
        marks = {"candidate_bound": False, "limitation": admission.unbound[name]} if receiptless else {}
        return {**marks, "reason": "the run history back to the re-run horizon is incomplete; "
                                   "the latest execution is unknown"}
    if receiptless:
        return _unbound_verdict(rec, admission.unbound[name], admission)
    if name == PROMISE_GATE:
        rec = _promise_record(rec, admission)
    return _bound_verdict(name, rec, admission)


def evaluate(records: dict[str, dict], now: dt.datetime, window_days: float, *,
             candidate: Candidate, advisory: tuple[str, ...] = (),
             unbound: dict[str, str] | None = None,
             pin_at: dt.datetime | None = None, profile: str = "rc") -> dict:
    """Admit each gate from the run that executed last.

    A bound gate counts only the newest run whose report names `candidate`. A gate with no such
    receipt can still pass, and the reason is exactly "pass (manifest-pin bound, no receipt)":
    its newest completed trunk run succeeded, started strictly after `pin_at`, falls inside the
    window, and is not diagnostic or focused where a report says so. An older green never fills
    in for a newer failure. The aggregate is admissible only when every non-advisory gate is green.
    """
    admission = Admission(candidate, now - dt.timedelta(days=window_days), window_days, pin_at,
                       UNBOUND_GATE_LIMITATIONS if unbound is None else unbound, profile)
    gates = {name: {**_blank_gate(name, advisory), **_gate_verdict(name, rec, admission)}
             for name, rec in records.items()}
    red = sorted(n for n, g in gates.items() if g["verdict"] != "green" and not g["advisory"])
    advisory_red = sorted(n for n, g in gates.items() if g["verdict"] != "green" and g["advisory"])
    limitations = sorted(n for n, g in gates.items() if g["verdict"] == "limitation")
    return {
        "evaluated_at": now.replace(microsecond=0).isoformat(),
        "window_days": window_days,
        "candidate": {
            "server_sha": candidate.server_sha,
            "server_digest": candidate.server_digest,
            "platform_lock": candidate.platform_lock,
        },
        "manifest_pin_at": pin_at.replace(microsecond=0).isoformat() if pin_at else None,
        "manifest_pin_bound": sorted(
            n for n, g in gates.items() if g.get("binding") == "manifest-pin"),
        "admissible": not red,
        "red": red,
        "advisory_red": advisory_red,
        "limitations": limitations,
        "gates": gates,
    }


def render_markdown(result: dict) -> str:
    candidate = result.get("candidate") or {}
    lines = [
        "| Gate | Verdict | Last green on trunk | Build | Run |",
        "|---|---|---|---|---|",
    ]
    for name in sorted(result["gates"]):
        g = result["gates"][name]
        when = (g["last_green_at"] or "never")[:10]
        run = f"[run]({g['last_green_run']})" if g["last_green_run"] else "—"
        build = f"`{g['last_green_build']}`" if g["last_green_build"] else "—"
        if g["verdict"] == "green":
            mark = "✅"
        elif g.get("advisory"):
            mark = "⚠️"
        else:
            mark = "❌"
        lines.append(f"| `{name}` | {mark} {g['reason']} | {when} | {build} | {run} |")
    identity = ""
    if candidate:
        identity = (f"Candidate honua-server `{candidate.get('server_sha')}` "
                    f"digest `{candidate.get('server_digest')}` "
                    f"platform lock `{candidate.get('platform_lock')}`.\n\n")
    head = (f"Window: {result['window_days']:g} days ending {result['evaluated_at']}. "
            f"Admissible: **{'yes' if result['admissible'] else 'no'}**"
            + (f" — red: {', '.join(result['red'])}" if result["red"] else "") + "\n\n")
    tail = ""
    pinned = [n for n, g in sorted(result["gates"].items()) if g.get("binding") == "manifest-pin"]
    if pinned:
        tail += (f"\nThese gates passed as `{MANIFEST_PIN_PASS}`. That binding is weaker than a "
                 "candidate receipt: the newest completed trunk run was a success, started after the "
                 "platform-manifest pin, inside the window, and was not diagnostic, focused, or partial "
                 "where the workflow exposes that. The receipt each gate does not publish:\n")
        for name in pinned:
            tail += f"- `{name}`: {result['gates'][name].get('limitation')}\n"
    advisory = sorted(n for n, g in result["gates"].items() if g.get("advisory"))
    if advisory:
        tail += ("\nAdvisory (Preview evidence, reported, not required for rc under the 2026-10-25 founder "
                 "re-tier): " + ", ".join(f"`{g}`" for g in advisory) + "\n")
    if result.get("deferred_to_ga"):
        tail += ("\nDeferred to GA (reported, not required for rc): "
                + ", ".join(f"`{g}`" for g in result["deferred_to_ga"]) + "\n")
    outcomes = result["gates"].get(PROMISE_GATE, {}).get("outcomes")
    if outcomes:
        from release_outcomes import render_markdown as render_outcomes
        tail += render_outcomes(outcomes)
    return identity + head + "\n".join(lines) + "\n" + tail


def server_identity(path: str) -> tuple[str, str]:
    """honua-server sha and image digest pinned in platform-manifest.yaml."""
    try:
        data = yaml.safe_load(open(path, encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    server = ((data.get("components") or {}).get("honua-server") or {}) if isinstance(data, dict) else {}
    sha = normalize_sha(server.get("sha") if isinstance(server, dict) else None)
    digest = normalize_digest(server.get("digest") if isinstance(server, dict) else None)
    if not sha or not digest:
        raise ValueError(f"{path} components.honua-server is missing a full sha or sha256 digest")
    return sha, digest




PROMISE_ARTIFACT = "release-promise-receipts"
_RECEIPT_LIMIT = 1_000_000


@dataclass(frozen=True)
class ReceiptSource:
    """Where one document comes from: a workflow, the file at the root of its artifact, and that artifact.
    With a `commit`, only runs on that commit are read."""
    repo: str
    workflow: str
    receipt: str
    artifact: str = PROMISE_ARTIFACT
    commit: str = ""


def _artifact_file(source: ReceiptSource, run_id: int, token: str) -> bytes | None:
    """The file at the root of the one named artifact of a run, or None."""
    listing = _get(f"{API}/repos/{source.repo}/actions/runs/{run_id}/artifacts?per_page=100", token)
    found = [a for a in listing.get("artifacts") or []
             if a.get("name") == source.artifact and not a.get("expired")]
    if len(found) != 1 or not 0 < (found[0].get("size_in_bytes") or 0) <= _RECEIPT_LIMIT:
        return None
    blob = _get_bytes(f"{API}/repos/{source.repo}/actions/artifacts/{found[0]['id']}/zip", token, _RECEIPT_LIMIT + 1)
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            return archive.read(source.receipt)
    except (KeyError, zipfile.BadZipFile):
        return None


def _promise_receipt(source: ReceiptSource, run_id: int, token: str) -> dict | None:
    """The document in that file, or None."""
    content = _artifact_file(source, run_id, token)
    try:
        doc = json.loads(content or b"")
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


LOCK_SOURCE = ReceiptSource("honua-io/honua-release", "release-train.yml", "platform-lock.json", "candidate-manifest")


@functools.lru_cache(maxsize=1)
def _locked_images(token: str) -> dict[str, str | None]:
    """The server image of every candidate the release train froze. A candidate ID is the hash of its lock."""
    listing = f"{API}/repos/{LOCK_SOURCE.repo}/actions/workflows/{LOCK_SOURCE.workflow}/runs?branch=trunk"
    frozen, _ = _completed_history(listing, token, dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    locks = [lock for lock in (_artifact_file(LOCK_SOURCE, run["id"], token) for run in frozen) if lock]
    candidates = [promise.Candidate.from_lock(lock) for lock in locks]
    return {candidate.id: candidate.identities["serverDigest"] for candidate in candidates}


def _server_digest(run: dict, token: str, candidate: promise.Candidate) -> str | None:
    """The server image the run tested: the one it observed, or else the one locked by the candidate it names."""
    observed = (run["receipt"] or {}).get("observed")
    if isinstance(observed, dict) and isinstance(observed.get("serverDigest"), str):
        return observed["serverDigest"]
    named = promise.DIGEST_RE.findall(str(run.get("display_title")))
    if not named or candidate.id in named:
        return candidate.identities["serverDigest"] if named else None
    return _locked_images(token).get(named[0])


def commit_runs(source: ReceiptSource, token: str) -> list[dict] | None:
    """Every run of the workflow on the source's commit, however old, with how its earlier attempts ended, or
    None when they could not be listed in full."""
    listing = (f"{API}/repos/{source.repo}/actions/workflows/{urllib.parse.quote(source.workflow)}/runs?"
               + urllib.parse.urlencode({"head_sha": source.commit}))
    raws, complete = _completed_history(listing, token, dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    if not complete:
        return None
    return [run_history.with_history(run, f"{API}/repos/{source.repo}/actions/runs/{run['id']}", lambda url: _get(url, token))
            for run in map(_slim, raws)]


def _runs_with_receipts(source: ReceiptSource, token: str) -> list[dict] | None:
    runs = commit_runs(source, token)
    return runs if runs is None else [run | {"receipt": _promise_receipt(source, run["id"], token)} for run in runs]


def _with_failure_record(run: dict, repo: str, token: str) -> dict:
    """The run with how its earlier attempts ended and, when it failed, whether it began and the rig fault GitHub recorded."""
    run_url = f"{API}/repos/{repo}/actions/runs/{run['id']}"

    def read(url: str) -> dict:
        return _get(url, token)

    known = run_history.with_history(run, run_url, read)
    if run.get("status") != "completed" or run.get("conclusion") == "success":
        return known
    jobs = run_history.run_jobs(run_url, read)
    left_nothing_to_judge = run.get("run_attempt") == 1 and run["receipt"] is None
    return known | {"never_began": run_history.never_began(run, jobs),
                    "fault": unstarted_job_fault(jobs) if left_nothing_to_judge else None}


def _producer_runs(source: ReceiptSource, token: str, admission: promise.Admission) -> list[dict] | None:
    """The producer's runs back to the re-run horizon, or None when that history could not be read in full.

    A run that ended before the window proves nothing, but a failure of the candidate or its image in it still counts."""
    since = admission.now - admission.window
    listing = (f"{API}/repos/{source.repo}/actions/workflows/{urllib.parse.quote(source.workflow)}/runs?"
               + urllib.parse.urlencode({"branch": "trunk"}))
    raws, complete = _completed_history(listing, token, since - RERUN_HORIZON)
    if not complete:
        return None
    runs = []
    for run in map(_slim, raws):
        if (instant(run.get("updated_at")) or since) >= since or promise.DIGEST_RE.search(str(run.get("display_title"))):
            run["receipt"] = _promise_receipt(source, run["id"], token)
            run = _with_failure_record(run, source.repo, token)
            run["server_digest"] = _server_digest(run, token, admission.candidate)
        runs.append(run)
    return runs


def _row_runs(row: dict, token: str, admission: promise.Admission) -> dict:
    producer, commit = row["producer"], admission.candidate.server_sha
    if row["id"] in promise.COMMIT_BOUND_ROWS:
        return {workflow: _runs_with_receipts(ReceiptSource(producer["repo"], workflow, row["receipt"], commit=commit), token)
                for workflow in producer["workflows"]} if commit else {}
    return {workflow: _producer_runs(ReceiptSource(producer["repo"], workflow, row["receipt"]), token, admission)
            for workflow in producer["workflows"]}


def fetch_promise_records(contract: dict, token: str, admission: promise.Admission) -> dict:
    """Runs of every built producer workflow, each with its row receipt: those on the candidate commit for a
    commit-bound row, and the trunk runs inside the window for every other."""
    records = {}
    for row in contract["rows"]:
        producer = row["producer"]
        if producer["state"] != "built" or producer.get("source") == promise.MANIFEST_INPUT:
            continue
        records[row["id"]] = _row_runs(row, token, admission)
    return records


def _manifest_input(path: str, actor: str) -> dict:
    if not path:
        return {}
    try:
        receipt = json.loads(Path(path).read_bytes()[:4097])
    except (OSError, ValueError):
        receipt = None
    return {promise.MANIFEST_INPUT: {"actor": actor, "receipt": receipt}}


def _admission_report(args: argparse.Namespace, token: str) -> dict:
    contract = promise.load_contract(Path(args.promise))
    rulings = json.loads(Path(args.rulings).read_text(encoding="utf-8"))
    problems = promise.rulings_problems(rulings)
    if problems:
        raise ValueError("; ".join(problems))
    candidate = promise.Candidate.from_lock(Path(args.platform_lock_file).read_bytes())
    now = dt.datetime.now(dt.timezone.utc)
    admission = promise.Admission(candidate, now, dt.timedelta(days=args.window_days or contract["windowDays"]),
                                  rulings)
    records = fetch_promise_records(contract, token, admission)
    records[promise.SECURITY_SUMMARY_ROW] = _manifest_input(args.security_summary, args.security_summary_actor)
    report = promise.evaluate(contract, records, admission)
    report["candidate"] = {"server_sha": candidate.server_sha,
                           "server_digest": candidate.identities["serverDigest"],
                           "platform_lock": candidate.id}
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--platform-lock-file", required=True, help="candidate platform-lock.json; its sha256 is the candidate ID")
    ap.add_argument("--promise", default=str(promise.CONTRACT))
    ap.add_argument("--rulings", default=str(promise.RULINGS))
    ap.add_argument("--window-days", type=float, default=None, help="default: the promise's windowDays")
    ap.add_argument("--security-summary", default="", help="security-open-high receipt supplied by a trusted operator")
    ap.add_argument("--security-summary-actor", default="", help="authenticated actor supplying that receipt")
    ap.add_argument("--out", default="gate-window.json")
    ap.add_argument("--markdown", default=None)
    ap.add_argument("--enforce", action="store_true", help="exit 1 unless the candidate is admissible")
    args = ap.parse_args(argv)
    if args.window_days is not None and args.window_days <= 0:
        ap.error("--window-days must be positive")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("GH_TOKEN is required (anonymous Actions API calls 404)", file=sys.stderr)
        return 2
    try:
        report = _admission_report(args, token)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        print(f"rc gate window: {exc}", file=sys.stderr)
        return 2
    Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md = promise.render_markdown(report)
    if args.markdown:
        Path(args.markdown).write_text(md, encoding="utf-8")
    print(md)
    if args.enforce and not report["admissible"]:
        print(f"rc gate window: not admissible; red: {', '.join(report['red']) or 'refused waiver'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
