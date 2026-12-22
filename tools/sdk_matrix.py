#!/usr/bin/env python3
"""Orchestrate cross-repo SDK and client matrix runs against immutable server targets."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sys
import time
import yaml

from nightly_receipts import (
    ApiError,
    CANDIDATE_TAG,
    DISPATCH_REF,
    Gh,
    dispatch,
    dispatched_run,
    ensure_candidate_tag,
    protocol_candidate,
    verify_run,
)
from sdk_matrix_receipt import manifest_component_sha, render_markdown, summarize_results

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "certification"))
from exact_semver import is_exact_semver

CATALOG_SCHEMA = "honua.sdk-matrix-targets/v1"
VALID_TIERS = ("ga", "preview", "experimental")
VALID_MODES = ("dispatch", "observe")
VALID_SCOPES = ("ga", "all")
VALID_TARGET_MODES = ("pinned", "trunk", "both")
VALID_CLIENT_REF_MODES = ("trunk", "pinned")
DEFAULT_POLL_SECONDS = 30
PLACEHOLDERS = ("{server_image}", "{server_sha}", "{cut_at}")


@dataclass(frozen=True)
class ServerTarget:
    label: str
    server_image: str
    server_sha: str
    cut_at: str


@dataclass(frozen=True)
class PlanRequest:
    target_mode: str
    scope: str
    trunk_target: ServerTarget | None = None
    client_ref_mode: str = "trunk"


@dataclass(frozen=True)
class WaitConfig:
    timeout_seconds: int
    poll_seconds: int = DEFAULT_POLL_SECONDS


def _target_from_candidate(label: str, candidate: dict[str, str]) -> ServerTarget:
    return ServerTarget(label, candidate["server_image"], candidate["server_sha"], candidate["cut_at"])


def validate_server_target(target: ServerTarget) -> ServerTarget:
    if not target.label.strip():
        raise ValueError("server target label must be non-empty")
    digest = target.server_image.split("@", 1)[1] if "@" in target.server_image else ""
    synthetic = {
        "components": {"honua-server": {"image": target.server_image, "sha": target.server_sha, "digest": digest}},
        "protocolCertification": {"candidateCutAt": target.cut_at},
    }
    return _target_from_candidate(target.label, protocol_candidate(synthetic))


def _with_digest_image(manifest: dict) -> dict:
    components = dict((manifest or {}).get("components") or {})
    server = dict(components.get("honua-server") or {})
    image, digest = str(server.get("image") or ""), str(server.get("digest") or "")
    if image and digest and "@" not in image:
        repo = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
        server["image"] = f"{repo}@{digest}"
    components["honua-server"] = server
    return {**(manifest or {}), "components": components}


def pinned_server_target(manifest: dict) -> ServerTarget:
    return _target_from_candidate("pinned", protocol_candidate(_with_digest_image(manifest)))


def validate_catalog(catalog: dict) -> list[dict]:
    if not isinstance(catalog, dict) or catalog.get("schema") != CATALOG_SCHEMA:
        raise ValueError(f"catalog schema must be {CATALOG_SCHEMA!r}")
    clients = catalog.get("clients")
    if not isinstance(clients, list) or not clients:
        raise ValueError("catalog must declare at least one client")
    seen: set[str] = set()
    for client in clients:
        _validate_client(client, seen)
    return clients


def _validate_client(client: dict, seen: set[str]) -> None:
    if not isinstance(client, dict):
        raise ValueError("catalog client entry must be an object")
    client_id = str(client.get("id") or "")
    if not client_id or client_id in seen:
        raise ValueError(f"client id missing or duplicated: {client_id!r}")
    seen.add(client_id)
    if client.get("tier") not in VALID_TIERS:
        raise ValueError(f"client {client_id!r} tier must be in {VALID_TIERS}")
    if client.get("mode") not in VALID_MODES:
        raise ValueError(f"client {client_id!r} mode must be in {VALID_MODES}")
    repo = str(client.get("repository") or "")
    if repo.count("/") != 1 or any(not part for part in repo.split("/")):
        raise ValueError(f"client {client_id!r} repository must be owner/name")
    if not str(client.get("workflow") or "").endswith(".yml"):
        raise ValueError(f"client {client_id!r} workflow must be a .yml filename")
    if not DISPATCH_REF.fullmatch(str(client.get("ref") or "")):
        raise ValueError(f"client {client_id!r} ref must be refs/heads/* or refs/tags/*")
    inputs = client.get("inputs")
    if not isinstance(inputs, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in inputs.items()):
        raise ValueError(f"client {client_id!r} inputs must be a string map")


def render_inputs(template: dict[str, str], target: ServerTarget) -> dict[str, str]:
    values = {
        "{server_image}": target.server_image,
        "{server_sha}": target.server_sha,
        "{cut_at}": target.cut_at,
    }
    rendered: dict[str, str] = {}
    for key, raw in template.items():
        if raw.startswith("{") and raw.endswith("}") and raw not in PLACEHOLDERS:
            raise ValueError(f"unknown placeholder {raw!r} for input {key!r}")
        rendered[key] = values.get(raw, raw)
    return rendered


def _resolve_client_ref(client: dict, manifest: dict, client_ref_mode: str) -> tuple[str, str | None]:
    if client_ref_mode == "trunk":
        return client["ref"], None
    component_key = str(client.get("manifest_component") or "").strip()
    if not component_key:
        raise ValueError(f"client {client['id']!r} lacks manifest_component for pinned ref mode")
    sha = manifest_component_sha(manifest, component_key)
    return f"{CANDIDATE_TAG}{sha}", sha


def resolve_targets(manifest: dict, request: PlanRequest) -> tuple[list[ServerTarget], list[str]]:
    if request.target_mode not in VALID_TARGET_MODES:
        raise ValueError(f"target_mode must be in {VALID_TARGET_MODES}")
    if request.scope not in VALID_SCOPES:
        raise ValueError(f"scope must be in {VALID_SCOPES}")
    if request.client_ref_mode not in VALID_CLIENT_REF_MODES:
        raise ValueError(f"client_ref_mode must be in {VALID_CLIENT_REF_MODES}")
    notes: list[str] = []
    targets: list[ServerTarget] = []
    pinned = pinned_server_target(manifest)
    if request.target_mode in ("pinned", "both"):
        targets.append(pinned)
    if request.target_mode in ("trunk", "both"):
        if request.trunk_target is None:
            raise ValueError("trunk target requires trunk_server_image, trunk_server_sha, and trunk_cut_at")
        trunk = validate_server_target(request.trunk_target)
        if targets and trunk.server_image == pinned.server_image:
            notes.append("trunk server target matches pinned digest; deduplicated to avoid redundant runs")
        else:
            targets.append(trunk)
    return targets, notes


def _pinned_js_package(manifest: dict, component_key: str) -> str:
    component = manifest["components"].get(component_key)
    artifacts = manifest.get("clientArtifacts")
    artifact = artifacts.get(component_key) if isinstance(artifacts, dict) else None
    if not isinstance(component, dict) or not isinstance(artifact, dict):
        raise ValueError("SDK matrix JS requires both component and published artifact")
    name = artifact.get("package")
    if name not in ("@honua/sdk-js", "@honua/sdk") or component.get("artifact") != f"npm:{name}":
        raise ValueError("SDK matrix JS package identity mismatch")
    version = artifact.get("version")
    if (not is_exact_semver(version) or version != component.get("version")
            or (name == "@honua/sdk" and version.startswith("0."))):
        raise ValueError("SDK matrix JS requires matching exact versions for this package generation")
    if artifact.get("sourceSha") != component["sha"]:
        raise ValueError("SDK matrix JS published source differs from selected revision")
    return name


def build_plan(catalog: dict, manifest: dict, request: PlanRequest) -> dict:
    clients = validate_catalog(catalog)
    targets, notes = resolve_targets(manifest, request)
    selected = [c for c in clients if request.scope == "all" or c["tier"] == "ga"]
    refs = {c["id"]: _resolve_client_ref(c, manifest, request.client_ref_mode) for c in selected}
    # Moving trunk exercises the current package. A pinned run must keep the
    # identity of the selected client artifact, including historical releases.
    for index, client in enumerate(selected):
        if client["id"] == "sdk-js":
            name = ("@honua/sdk" if request.client_ref_mode == "trunk"
                    else _pinned_js_package(manifest, client["manifest_component"]))
            selected[index] = {**client, "name": name}
    entries = [_plan_entry(client, target, refs[client["id"]]) for target in targets for client in selected]
    return {
        "schema": "honua.sdk-matrix-plan/v1",
        "scope": request.scope,
        "target_mode": request.target_mode,
        "client_ref_mode": request.client_ref_mode,
        "targets": [asdict(t) for t in targets],
        "notes": notes,
        "entries": entries,
    }


def _plan_entry(client: dict, target: ServerTarget, client_ref: tuple[str, str | None]) -> dict:
    ref, client_sha = client_ref
    inputs = render_inputs(client["inputs"], target) if client["mode"] == "dispatch" else {}
    return {
        "client_id": client["id"],
        "client_name": client["name"],
        "manifest_component": client.get("manifest_component"),
        "tier": client["tier"],
        "mode": client["mode"],
        "server_target": target.label,
        "server_image": target.server_image,
        "server_sha": target.server_sha,
        "repository": client["repository"],
        "workflow": client["workflow"],
        "ref": ref,
        "client_sha": client_sha,
        "inputs": inputs,
    }


def _observe_entry(api, entry: dict) -> dict:
    if entry.get("client_sha"):
        query = f"head_sha={entry['client_sha']}&per_page=5"
    else:
        query = f"branch={entry['ref'].removeprefix('refs/heads/')}&per_page=5"
    path = f"repos/{entry['repository']}/actions/workflows/{entry['workflow']}/runs?{query}"
    listing = api("GET", path) or {}
    runs = [r for r in listing.get("workflow_runs") or [] if isinstance(r, dict)]
    completed = [r for r in runs if r.get("status") == "completed"]
    latest = completed[0] if completed else (runs[0] if runs else None)
    if latest is None:
        return {**entry, "run_id": None, "run_url": None, "status": "unobserved", "conclusion": "missing"}
    return {
        **entry,
        "run_id": latest.get("id"),
        "run_url": latest.get("html_url"),
        "status": latest.get("status"),
        "conclusion": latest.get("conclusion") or latest.get("status"),
    }


def _dispatch_entry(api, entry: dict) -> dict:
    client_sha = entry.get("client_sha")
    ref = ensure_candidate_tag(api, entry["repository"], client_sha) if client_sha else entry["ref"]
    run_id = dispatch(api, entry["repository"], entry["workflow"], ref, entry["inputs"])
    branch = None if client_sha else (ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None)
    run = verify_run(
        dispatched_run(api, entry["repository"], run_id),
        run_id=run_id,
        workflow=entry["workflow"],
        head_sha=client_sha,
        head_branch=branch,
    )
    return {
        **entry,
        "ref": ref,
        "run_id": run_id,
        "run_url": run.get("html_url") or f"https://github.com/{entry['repository']}/actions/runs/{run_id}",
        "status": run.get("status") or "queued",
        "conclusion": None,
    }


def _poll_row(api, row: dict) -> dict:
    try:
        run = api("GET", f"repos/{row['repository']}/actions/runs/{int(row['run_id'])}")
        if not isinstance(run, dict) or run.get("id") != int(row["run_id"]):
            raise LookupError(f"run {row['run_id']} read back as a different object")
        if run.get("status") != "completed":
            return {**row, "status": run.get("status") or row.get("status") or "in_progress"}
        return {**row, "status": "completed", "conclusion": run.get("conclusion") or "unknown"}
    except (ApiError, LookupError, ValueError) as exc:
        return {**row, "status": "error", "conclusion": "error", "error": str(exc)}


def _mark_timed_out(rows: list[dict], indexes: list[int], timeout_seconds: int) -> list[dict]:
    for idx in indexes:
        rows[idx] = {
            **rows[idx],
            "status": "timeout",
            "conclusion": "timeout",
            "error": f"run {rows[idx]['run_id']} not completed within {timeout_seconds}s",
        }
    return rows


def _collect_dispatched(api, dispatched: list[dict], wait: WaitConfig) -> list[dict]:
    rows = list(dispatched)
    deadline = time.monotonic() + wait.timeout_seconds
    while True:
        pending = [i for i, r in enumerate(rows) if r.get("conclusion") is None and r.get("run_id") is not None]
        if not pending:
            return rows
        for idx in pending:
            rows[idx] = _poll_row(api, rows[idx])
        still_pending = [i for i in pending if rows[i].get("conclusion") is None]
        if not still_pending:
            return rows
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _mark_timed_out(rows, still_pending, wait.timeout_seconds)
        time.sleep(min(wait.poll_seconds, remaining))


def execute_plan(api, plan: dict, wait: WaitConfig) -> dict:
    started: list[dict] = []
    for entry in plan["entries"]:
        try:
            row = _dispatch_entry(api, entry) if entry["mode"] == "dispatch" else _observe_entry(api, entry)
        except (ApiError, LookupError, ValueError) as exc:
            row = {**entry, "run_id": None, "run_url": None, "status": "dispatch_error", "conclusion": "error", "error": str(exc)}
        started.append(row)
    results = _collect_dispatched(api, started, wait)
    return summarize_results(plan, results)


def _trunk_from_args(args) -> ServerTarget | None:
    if not args.trunk_image and not args.trunk_sha and not args.trunk_cut_at:
        return None
    return ServerTarget("trunk", args.trunk_image or "", args.trunk_sha or "", args.trunk_cut_at or "")


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--target-mode", choices=VALID_TARGET_MODES, default="pinned")
    parser.add_argument("--scope", choices=VALID_SCOPES, default="all")
    parser.add_argument("--client-ref-mode", choices=VALID_CLIENT_REF_MODES, default="trunk")
    parser.add_argument("--trunk-image", default="")
    parser.add_argument("--trunk-sha", default="")
    parser.add_argument("--trunk-cut-at", default="")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan_cmd = commands.add_parser("plan")
    _add_common_args(plan_cmd)
    plan_cmd.add_argument("--out", type=Path, required=True)
    run_cmd = commands.add_parser("run")
    _add_common_args(run_cmd)
    run_cmd.add_argument("--timeout", type=int, default=2700)
    run_cmd.add_argument("--poll", type=int, default=DEFAULT_POLL_SECONDS)
    run_cmd.add_argument("--out", type=Path, required=True)
    run_cmd.add_argument("--markdown-out", type=Path)
    return parser


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def main(argv=None, api=None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        catalog = json.loads(args.catalog.read_text(encoding="utf-8"))
        manifest = yaml.safe_load(args.manifest.read_text(encoding="utf-8"))
        request = PlanRequest(args.target_mode, args.scope, _trunk_from_args(args), args.client_ref_mode)
        plan = build_plan(catalog, manifest, request)
        if args.command == "plan":
            _write_text(args.out, json.dumps(plan, indent=2) + "\n")
            print(f"Planned {len(plan['entries'])} matrix entries across {len(plan['targets'])} target(s)")
            return 0
        summary = execute_plan(api or Gh(), plan, WaitConfig(args.timeout, args.poll))
        _write_text(args.out, json.dumps(summary, indent=2) + "\n")
        markdown = render_markdown(summary)
        if args.markdown_out:
            _write_text(args.markdown_out, markdown)
        print(markdown)
        return 0 if summary["overall_status"] == "pass" else 1
    except (OSError, ValueError, LookupError, RuntimeError, TimeoutError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
