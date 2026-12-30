"""Release promise checks run by validate_platform.py: the candidate binding fields, and the v2 contract and producer liveness."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import planned_testers
import release_promise_v2 as promise
from candidate_lock_file import GATE_PLAN
from candidate_prefix import is_candidate_prefix, package_collisions
import semver
import yaml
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


def _check_installer_package(package: object, label: str, f) -> dict | None:
    if not isinstance(package, dict):
        f.error(f"manifest: {label} must declare url, manifestSha256 and templateSha256")
        return None
    url = package.get("url")
    if url != PENDING and not is_candidate_prefix(url):
        f.error(f"manifest: {label}.url must be the candidate prefix https URL or pending")
    for key in ("manifestSha256", "templateSha256"):
        if not _digest_or_pending(package.get(key)):
            f.error(f"manifest: {label}.{key} must be sha256:<64hex> or pending")
    return package


def _check_installer(installer: object, f) -> None:
    if not isinstance(installer, dict):
        f.error("manifest: installer is required: the installer commit and its candidate package")
        return
    if not _full_sha(installer.get("sha")):
        f.error("manifest: installer.sha must be a full 40-character commit SHA")
    package = _check_installer_package(installer.get("package"), "installer.package", f)
    if "qualificationPackage" not in installer:
        return
    qualification = _check_installer_package(installer.get("qualificationPackage"), "installer.qualificationPackage", f)
    for key in package_collisions(package, qualification):
        f.error(f"manifest: installer.qualificationPackage.{key} must differ from installer.package.{key}")


def check_candidate_binding(manifest: dict, f) -> None:
    """The candidate pins the installer, the Console bundle, and the server label."""
    _check_installer(manifest.get("installer"), f)
    components = manifest.get("components") or {}
    server = components.get("honua-server") or {}
    if not semver.is_semver(str(server.get("releaseVersion", ""))):
        f.error("manifest: honua-server.releaseVersion must be the exact version label baked into the image")
    console = components.get("honua-console") or {}
    if not DIGEST_RE.fullmatch(str(console.get("artifactSha256", ""))) or not console.get("artifactVersion"):
        f.error("manifest: honua-console must pin its static bundle (artifactSha256 and artifactVersion)")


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


def _called_gates(workflow: str, load) -> dict[str, list[str]]:
    """The job names under which a workflow runs each other local workflow, directly or through one it calls."""
    found: dict[str, list[str]] = {}
    for key, job in load(workflow)["jobs"].items():
        called = str(job.get("uses", ""))
        if not called.startswith("./.github/workflows/"):
            continue
        inner, name = called.rsplit("/", 1)[1], str(job.get("name", key))
        found.setdefault(inner, []).append(name)
        for deeper, names in _called_gates(inner, load).items():
            found.setdefault(deeper, []).extend(f"{name} / {below}" for below in names)
    return found


def unlisted_testers(contract: dict, root: Path = REPO_ROOT) -> list[str]:
    """Every workflow here that runs a built row's producer without being listed as another tester of that row."""
    workflows = root / ".github" / "workflows"

    def load(name: str) -> dict:
        return yaml.safe_load((workflows / name).read_text(encoding="utf-8"))

    problems = []
    called = {path.name: _called_gates(path.name, load) for path in sorted(workflows.glob("*.yml"))
              if set(load(path.name).get(True) or {}) != {"workflow_call"}}
    for row in contract["rows"]:
        producer = row["producer"]
        for gate in producer.get("workflows", ()) if producer["state"] == "built" and producer.get("repo") == "honua-io/honua-release" else ():
            listed = {(other["workflow"], job) for other in producer.get("alsoTestedBy", {}).get(gate, ()) for job in other.get("jobs", ())}
            problems += [f"row {row['id']}: {caller} runs {gate} as job {job!r}, but alsoTestedBy does not list it"
                         for caller, gates in called.items() for job in gates.get(gate, ()) if (caller, job) not in listed]
    return problems


def check_release_promise(f, last_trunk_success=None, now: dt.datetime | None = None) -> None:
    """The v2 contract is well formed, and every built row's producer exists and passed recently.

    Without `last_trunk_success` only local producer workflows are checked for existence."""
    try:
        contract = promise.load_contract()
    except (OSError, ValueError) as exc:
        f.error(f"release promise: {exc}")
        return
    plan = json.loads((REPO_ROOT / GATE_PLAN).read_text(encoding="utf-8"))
    for problem in unlisted_testers(contract) + planned_testers.case_problems(contract, plan) + planned_testers.named_twice(contract):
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
