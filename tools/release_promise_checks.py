"""Release promise checks run by validate_platform.py: the candidate binding fields, the Studio pin the
pinned Console serves, and the v2 contract, rulings and producer liveness."""
from __future__ import annotations

import base64
import datetime as dt
import json
import re
from pathlib import Path

import release_promise_v2 as promise
import semver
import trunk_reachability as tr
from execution_order import instant

REPO_ROOT = Path(__file__).resolve().parents[1]
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")
LIVENESS_DAYS = 30


def _full_sha(value: object) -> bool:
    return bool(FULL_SHA_RE.fullmatch(str(value or "")))


PENDING = "pending"


def _digest_or_pending(value: object) -> bool:
    return value == PENDING or bool(DIGEST_RE.fullmatch(str(value or "")))


def _check_installer(installer: object, f) -> None:
    if not isinstance(installer, dict):
        f.error("manifest: installer is required: the installer commit and its candidate package")
        return
    if not _full_sha(installer.get("sha")):
        f.error("manifest: installer.sha must be a full 40-character commit SHA")
    package = installer.get("package")
    if not isinstance(package, dict):
        f.error("manifest: installer.package must declare url, manifestSha256 and templateSha256")
        return
    url = package.get("url")
    if url != PENDING and not re.fullmatch(r"https://\S+/", str(url or "")):
        f.error("manifest: installer.package.url must be the candidate prefix https URL or pending")
    for key in ("manifestSha256", "templateSha256"):
        if not _digest_or_pending(package.get(key)):
            f.error(f"manifest: installer.package.{key} must be sha256:<64hex> or pending")


def check_candidate_binding(manifest: dict, f) -> None:
    """The candidate pins the installer, the Console bundle with its Studio release, and the server label."""
    _check_installer(manifest.get("installer"), f)
    components = manifest.get("components") or {}
    server = components.get("honua-server") or {}
    if not semver.is_semver(str(server.get("releaseVersion", ""))):
        f.error("manifest: honua-server.releaseVersion must be the exact version label baked into the image")
    console = components.get("honua-console") or {}
    if not DIGEST_RE.fullmatch(str(console.get("artifactSha256", ""))) or not console.get("artifactVersion"):
        f.error("manifest: honua-console must pin its static bundle (artifactSha256 and artifactVersion)")
    studio = console.get("studio")
    if (not isinstance(studio, dict) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", str(studio.get("tag", "")))
            or not DIGEST_RE.fullmatch(str(studio.get("assetSha256", "")))
            or not _full_sha(studio.get("sourceCommit"))):
        f.error("manifest: honua-console.studio must pin tag, assetSha256 and sourceCommit")


STUDIO_LOCK_PATH = "scripts/studio-release.lock.json"


def check_console_studio_lock(manifest: dict, client: tr.APIClient, f) -> None:
    """The Studio pin is the one the pinned Console commit serves."""
    console = (manifest.get("components") or {}).get("honua-console") or {}
    studio = console.get("studio") or {}
    path = f"repos/honua-io/honua-console/contents/{STUDIO_LOCK_PATH}?ref={console.get('sha')}"
    try:
        lock = json.loads(base64.b64decode(client.json(path)["content"]))
    except (tr.ReachabilityError, KeyError, TypeError, ValueError) as exc:
        f.error(f"exact-candidate: cannot read the Console Studio lock at the pinned sha: {exc}")
        return
    served = {"tag": lock.get("tag"), "assetSha256": "sha256:" + str(lock.get("sha256")),
              "sourceCommit": lock.get("sourceCommit")}
    if served != studio:
        f.error(f"exact-candidate: honua-console.studio {studio} differs from the Console's {STUDIO_LOCK_PATH} {served}")


def _local_workflow_exists(repo: str, workflow: str) -> bool:
    return repo != "honua-io/honua-release" or (REPO_ROOT / ".github" / "workflows" / workflow).is_file()


def github_trunk_success(client: tr.APIClient):
    """last_trunk_success(repo, workflow) for liveness_problems, read from the Actions API."""
    def last_trunk_success(repo: str, workflow: str):
        if not _local_workflow_exists(repo, workflow):
            raise FileNotFoundError(workflow)
        path = f"repos/{repo}/actions/workflows/{workflow}/runs?branch=trunk&status=success&per_page=30"
        try:
            runs = client.json(path).get("workflow_runs") or []
        except tr.ReachabilityError as exc:
            if "404" in str(exc) or "Not Found" in str(exc):
                raise FileNotFoundError(workflow) from exc
            raise
        own = [run for run in runs if (run.get("head_repository") or {}).get("full_name") == repo]
        return instant(own[0].get("created_at")) if own else None
    return last_trunk_success


def check_release_promise(f, last_trunk_success=None, now: dt.datetime | None = None) -> None:
    """The v2 contract and rulings are well formed, and every built row's producer exists and passed recently.

    Without `last_trunk_success` only local producer workflows are checked for existence."""
    try:
        contract = promise.load_contract()
        rulings = json.loads(promise.RULINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        f.error(f"release promise: {exc}")
        return
    for problem in promise.rulings_problems(rulings):
        f.error(f"release promise: {problem}")
    moment = now or dt.datetime.now(dt.timezone.utc)
    if last_trunk_success is None:
        def last_trunk_success(repo, workflow):
            if not _local_workflow_exists(repo, workflow):
                raise FileNotFoundError(workflow)
            return moment
    try:
        problems = liveness_problems(contract, last_trunk_success, moment)
    except tr.ReachabilityError as exc:
        problems = [f"release promise: producer history is unavailable: {exc}"]
    for problem in problems:
        f.error(problem)


def liveness_problems(contract: dict, last_trunk_success, now: dt.datetime) -> list[str]:
    """Built rows whose producer workflow is missing or has not passed on trunk within LIVENESS_DAYS.

    `last_trunk_success(repo, workflow)` returns the newest successful trunk run time, or None, and raises
    FileNotFoundError when the workflow does not exist."""
    problems = []
    oldest = now - dt.timedelta(days=LIVENESS_DAYS)
    for row in contract["rows"]:
        producer = row["producer"]
        if producer["state"] != "built" or producer.get("source") == promise.MANIFEST_INPUT:
            continue
        for workflow in producer["workflows"]:
            where = f"release promise row {row['id']}: {producer['repo']}/{workflow}"
            try:
                last = last_trunk_success(producer["repo"], workflow)
            except FileNotFoundError:
                problems.append(f"{where} does not exist")
                continue
            if last is None or last < oldest:
                problems.append(f"{where} has no successful trunk run in the last {LIVENESS_DAYS} days")
    return problems
