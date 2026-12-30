"""GitHub Actions artifact lookup and breach issue escalation for live failure-suite history."""
from __future__ import annotations

from dataclasses import dataclass
import io
import json
import os
import selectors
import subprocess
import sys
import time
from typing import Any, Callable
import zipfile
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from gate_validation import require_mapping, require_nonempty_str
from live_failure_flake_budget import FlakeBudgetError

HISTORY_FILENAME = "run-history.json"
MAX_HISTORY_ZIP_BYTES = 25 * 1024 * 1024
MAX_HISTORY_JSON_BYTES = 10 * 1024 * 1024
GH_READ_CHUNK_BYTES = 65536
GH_STDERR_LIMIT_BYTES = 65536
GH_MIN_WAIT_SECONDS = 0.01
GH_TIMEOUT_SECONDS = 60.0
WORKFLOW_FILENAME = "live-failure-suite.yml"
HISTORY_ARTIFACT_PREFIX = "live-failure-flake-history-"
SUITE_ARTIFACT_PREFIX = "live-failure-suite-"

GhRunner = Callable[[list[str]], bytes]


@dataclass(frozen=True)
class HistoryQuery:
    repo: str
    current_run_id: str = ""
    current_attempt: int = 1


@dataclass(frozen=True)
class _GhContext:
    repo: str
    gh_call: GhRunner


def _read_pipe_chunk(sel: selectors.BaseSelector, key: selectors.SelectorKey) -> bool:
    buf, limit, abort = key.data
    chunk = os.read(key.fd, GH_READ_CHUNK_BYTES)
    if not chunk:
        sel.unregister(key.fileobj)
        return False
    if len(buf) < limit:
        buf.extend(chunk[:limit - len(buf)])
    return abort and len(buf) > MAX_HISTORY_ZIP_BYTES


def _drain_selector(sel: selectors.BaseSelector, deadline: float) -> bool:
    while sel.get_map():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        if any(_read_pipe_chunk(sel, key) for key, _ in sel.select(remaining)):
            return False
    return False


def _abort_gh(proc: subprocess.Popen[bytes], message: str) -> None:
    proc.kill()
    proc.wait()
    raise FlakeBudgetError(message) from None


def _run_gh(args: list[str], timeout_seconds: float = GH_TIMEOUT_SECONDS) -> bytes:
    proc = subprocess.Popen(["gh", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    label = " ".join(args[:2])
    out, err = bytearray(), bytearray()
    deadline = time.monotonic() + timeout_seconds
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ, (out, MAX_HISTORY_ZIP_BYTES + 1, True))
            sel.register(proc.stderr, selectors.EVENT_READ, (err, GH_STDERR_LIMIT_BYTES, False))
            timed_out = _drain_selector(sel, deadline)
        if timed_out:
            _abort_gh(proc, f"gh {label} timed out after {timeout_seconds:g}s")
        if len(out) > MAX_HISTORY_ZIP_BYTES:
            _abort_gh(proc, f"gh {label} output exceeds size limit")
        rc = proc.wait(timeout=max(GH_MIN_WAIT_SECONDS, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        _abort_gh(proc, f"gh {label} timed out after {timeout_seconds:g}s")
    finally:
        proc.stdout.close()
        proc.stderr.close()
    if rc != 0:
        raise FlakeBudgetError(f"gh {label} failed: {err.decode('utf-8', errors='replace').strip() or rc}")
    return bytes(out)


def _read_history_member(archive: zipfile.ZipFile) -> dict[str, Any] | None:
    if HISTORY_FILENAME not in archive.namelist():
        return None
    if archive.getinfo(HISTORY_FILENAME).file_size > MAX_HISTORY_JSON_BYTES:
        raise FlakeBudgetError("prior run-history.json exceeds size limit")
    return json.loads(archive.read(HISTORY_FILENAME).decode("utf-8"))


def _extract_history_from_zip(raw_zip: bytes) -> dict[str, Any] | None:
    if len(raw_zip) > MAX_HISTORY_ZIP_BYTES:
        raise FlakeBudgetError("prior history artifact zip exceeds size limit")
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
            return _read_history_member(archive)
    except (zipfile.BadZipFile, UnicodeDecodeError, ValueError) as exc:
        raise FlakeBudgetError(f"prior run-history.json is unreadable: {exc}") from None


def _artifact_attempt(name: str, run_id: str) -> tuple[int, bool] | None:
    for prefix, dedicated in ((HISTORY_ARTIFACT_PREFIX, True), (SUITE_ARTIFACT_PREFIX, False)):
        full = f"{prefix}{run_id}-"
        suffix = name[len(full):] if name.startswith(full) else ""
        if suffix.isdigit() and int(suffix) >= 1:
            return int(suffix), dedicated
    return None


def _artifact_recency(artifact: dict[str, Any]) -> tuple[str, int]:
    return (str(artifact.get("created_at") or ""), int(artifact.get("id") or 0))


def _run_artifacts(ctx: _GhContext, run_id: str, max_attempt: int | None = None) -> list[dict[str, Any]]:
    endpoint = f"repos/{ctx.repo}/actions/runs/{run_id}/artifacts?per_page=100"
    payload = json.loads(ctx.gh_call(["api", endpoint]).decode("utf-8"))
    by_attempt: dict[int, tuple[bool, int, dict[str, Any]]] = {}
    for item in payload.get("artifacts") or []:
        parsed = None if item.get("expired") else _artifact_attempt(str(item.get("name", "")), run_id)
        if parsed is None or (max_attempt is not None and parsed[0] >= max_attempt):
            continue
        rank = (parsed[1], int(item.get("id") or 0))
        if parsed[0] not in by_attempt or rank > by_attempt[parsed[0]][:2]:
            by_attempt[parsed[0]] = (rank[0], rank[1], item)
    return [by_attempt[att][2] for att in sorted(by_attempt, reverse=True)]


def _load_artifact_history(ctx: _GhContext, artifact: dict[str, Any]) -> dict[str, Any] | None:
    size = artifact.get("size_in_bytes")
    if type(size) is not int or size <= 0 or size > MAX_HISTORY_ZIP_BYTES:
        raise FlakeBudgetError(f"prior history artifact {artifact.get('name')} has invalid size_in_bytes: {size}")
    raw_zip = ctx.gh_call(["api", f"repos/{ctx.repo}/actions/artifacts/{artifact['id']}/zip"])
    return _extract_history_from_zip(raw_zip)


def _next_candidate_beats_run(candidates: list[dict[str, Any]], next_run: dict[str, Any] | None) -> bool:
    if not candidates:
        return False
    run_updated = "" if next_run is None else str(next_run.get("updated_at") or "")
    return next_run is None or (bool(run_updated) and _artifact_recency(candidates[0])[0] > run_updated)


def _prior_runs(query: HistoryQuery, gh_call: GhRunner) -> list[dict[str, Any]]:
    endpoint = f"repos/{query.repo}/actions/workflows/{WORKFLOW_FILENAME}/runs?branch=trunk&per_page=100"
    try:
        payload = json.loads(gh_call(["api", endpoint]).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FlakeBudgetError(f"failed to parse prior workflow runs: {exc}") from None
    runs = [
        run for run in (payload.get("workflow_runs") or [])
        if run.get("id") and str(run.get("id")) != query.current_run_id
    ]
    runs.sort(key=lambda run: (str(run.get("updated_at") or ""), int(run["id"])), reverse=True)
    return runs


def fetch_prior_history(query: HistoryQuery, gh_call: GhRunner = _run_gh) -> dict[str, Any] | None:
    ctx = _GhContext(query.repo, gh_call)
    runs = _prior_runs(query, gh_call)
    candidates: list[dict[str, Any]] = []
    if query.current_run_id and query.current_attempt > 1:
        candidates = _run_artifacts(ctx, query.current_run_id, query.current_attempt)
    candidates.sort(key=_artifact_recency, reverse=True)
    run_idx = 0
    while candidates or run_idx < len(runs):
        next_run = runs[run_idx] if run_idx < len(runs) else None
        if not _next_candidate_beats_run(candidates, next_run):
            candidates.extend(_run_artifacts(ctx, str(runs[run_idx]["id"])))
            candidates.sort(key=_artifact_recency, reverse=True)
            run_idx += 1
            continue
        artifact = candidates.pop(0)
        if (history := _load_artifact_history(ctx, artifact)) is not None:
            return history
        print(
            f"::warning::Prior artifact {artifact.get('name')} had no {HISTORY_FILENAME}; skipping it",
            file=sys.stderr,
        )
    if runs or query.current_attempt > 1:
        print(
            f"::warning::Prior live-failure-suite runs exist on trunk, but none retained a usable {HISTORY_FILENAME}; starting fresh",
            file=sys.stderr,
        )
    return None


def _issue_body(escalation: dict[str, Any], run_url: str) -> str:
    return (
        f"Live failure-suite case `{escalation['caseId']}` breached the configured flake budget.\n\n"
        f"- Reason: {escalation['reason']}\n"
        f"- Workflow run: {run_url}\n"
        "- Contract: `contracts/live-failure-flake-budget.json`\n"
    )


def _find_open_issue(title: str, gh_call: GhRunner) -> int | None:
    raw = gh_call(["issue", "list", "--state", "open", "--search", f'"{title}" in:title', "--json", "number,title"])
    issues = json.loads(raw.decode("utf-8"))
    return next((int(issue["number"]) for issue in issues if issue.get("title") == title), None)


def _ensure_missing_labels(labels: list[str], gh_call: GhRunner) -> None:
    for label in labels:
        raw = gh_call(["label", "list", "--search", label, "--limit", "100", "--json", "name"]).decode("utf-8")
        if not any(str(item.get("name", "")).lower() == label.lower() for item in json.loads(raw)):
            gh_call(["label", "create", label, "--description", "Live failure suite flake budget escalation"])


def _escalate_one(escalation: dict[str, Any], run_url: str, gh_call: GhRunner) -> str:
    if escalation.get("action") != "open_or_update_issue":
        raise FlakeBudgetError(f"unsupported escalation action: {escalation.get('action')}")
    title = require_nonempty_str(escalation.get("title"), "escalation.title", FlakeBudgetError)
    body = _issue_body(escalation, run_url)
    existing = _find_open_issue(title, gh_call)
    if existing is not None:
        gh_call(["issue", "comment", str(existing), "--body", body])
        return f"commented:#{existing}"
    labels = [str(label) for label in escalation.get("labels") or []]
    _ensure_missing_labels(labels, gh_call)
    label_args = [arg for label in labels for arg in ("--label", label)]
    gh_call(["issue", "create", "--title", title, "--body", body, *label_args])
    return f"created:{title}"


def escalate_breaches(report: Any, run_url: str, gh_call: GhRunner = _run_gh) -> list[str]:
    escalations = require_mapping(report, "report", FlakeBudgetError).get("escalations") or []
    if not isinstance(escalations, list):
        raise FlakeBudgetError("report.escalations: expected list")
    return [
        _escalate_one(require_mapping(item, f"report.escalations[{idx}]", FlakeBudgetError), run_url, gh_call)
        for idx, item in enumerate(escalations)
    ]
