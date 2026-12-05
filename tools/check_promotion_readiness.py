#!/usr/bin/env python3
"""Fail-closed burn-in decision for promotion of an exact RC bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from arc_coverage import journey_cell_credit


SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
RUN_ID_RE = re.compile(r"^[1-9][0-9]*$")


class ReadinessError(ValueError):
    pass


def _time(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z", value):
        raise ReadinessError(f"{field} must be an RFC3339 UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ReadinessError(f"{field} must be an RFC3339 UTC timestamp") from exc
    if parsed.tzinfo != timezone.utc:
        raise ReadinessError(f"{field} must be UTC")
    return parsed


def _digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _run_id(value: Any, field: str) -> str:
    value = str(value)
    if not RUN_ID_RE.fullmatch(value):
        raise ReadinessError(f"{field} must be a positive Actions run id")
    return value


def _load(path: Path, field: str) -> dict[str, Any]:
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ReadinessError(f"{field} contains duplicate JSON key {key!r}")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ReadinessError(f"{field} contains a nonstandard JSON number")

    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys,
                           parse_constant=invalid_constant)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReadinessError(f"{field} is unreadable: {exc}") from exc
    if not isinstance(value, dict):
        raise ReadinessError(f"{field} must be a JSON object")
    return value


# R21: required classes and their production tier. Additional consumed classes must
# be explicitly declared too; declarations cannot change these mandated tiers.
COMPATIBILITY_CERTIFICATE_CLASS = "esri-bundle"

EVIDENCE_CLASSES = {
    **dict.fromkeys(("build-test", "contract", "sbom", "security", "upgrade",
                     "capacity-soak", "dr", "ecs-certification", "protocol-ledger",
                     "deterministic-journey", "nightly-model-journey", "executable-docs", "installed-clients"), "nightly"),
    **dict.fromkeys(("genuine-model-journey", "update-rollback", COMPATIBILITY_CERTIFICATE_CLASS, "cite"), "qualifying"),
}
# Founder re-tier 2026-10-25: AWS ECS is the only GA cloud target. Lambda (aws-serverless) joins
# EKS/Helm (owner amendment 2026-10-16) as informational Preview. Preview evidence cannot replace
# any required cell.
ECS_POSTGRES_CELL = "aws-ecs/postgresql"
GA_CELLS = frozenset({ECS_POSTGRES_CELL})
# Historical Redis-off receipts record one refusal before update, after update, and after rollback.
HISTORICAL_UPDATE_ROLLBACK_REFUSAL_COUNT = 3
EVIDENCE_DETAILS = {
    "ecs-certification": ". PostgreSQL ECS full workflow completed with the exact candidate image",
}
# Policy maximum between a receipt's completion and its freshUntil. A producer may set a
# shorter bound but never a longer one, so the promotion window always closes. A declared
# class without a maximum here refuses.
MAX_FRESHNESS = {
    **dict.fromkeys(("build-test", "contract", "sbom", "security", "upgrade",
                     "capacity-soak", "dr", "ecs-certification", "protocol-ledger",
                     "deterministic-journey", "nightly-model-journey", "executable-docs", "installed-clients",
                     "genuine-model-journey", "update-rollback"), timedelta(days=7)),
    **dict.fromkeys((COMPATIBILITY_CERTIFICATE_CLASS, "cite"), timedelta(days=14)),
}
CANARY_SLOT = timedelta(hours=6, minutes=30)
JOURNEYS = {
    "deterministic-journey": ("deterministic", GA_CELLS),
    "nightly-model-journey": ("genuine-model", GA_CELLS),
    "genuine-model-journey": ("genuine-model", GA_CELLS),
}


def _completed_postgres_workflow(proof: dict[str, Any]) -> bool:
    job = proof.get("jobProof")
    return (proof.get("profile") == "full-workflow"
            and proof.get("executionOutcome") == "completed"
            and proof.get("functionalGpExecuted") is True
            and isinstance(job, dict) and job.get("store") == "postgresql"
            and isinstance(job.get("jobId"), str) and bool(job["jobId"].strip())
            and job.get("terminalState") == "succeeded" and _is_digest(job.get("outputSha256")))


def _attempt_matches_profile(attempt: dict[str, Any], cell: str, mode: str) -> bool:
    if cell == ECS_POSTGRES_CELL:
        return attempt.get("profile") == "full-workflow"
    redis_off = cell.endswith("/redis-off")
    if mode == "genuine-model":
        profile, outcome = (("redis-off-serving-refusal", "refused") if redis_off else ("full-workflow", "completed"))
        return (attempt.get("profile") == profile and attempt.get("executionOutcome") == outcome
                and attempt.get("functionalGpExecuted") is (not redis_off)
                and attempt.get("status") == "pass" and attempt.get("failureAttribution") is None)
    if mode == "deterministic" and redis_off:
        return attempt.get("profile") == "redis-off-serving-refusal"
    return True


def _terminal_attempt_matches_profile(attempt: dict[str, Any], cell: str, mode: str) -> bool:
    if attempt.get("status") != "pass":
        return False
    if cell == ECS_POSTGRES_CELL:
        return _completed_postgres_workflow(attempt) and attempt.get("failureAttribution") is None
    if mode == "deterministic" and cell.endswith("/redis-off"):
        return attempt.get("executionOutcome") == "refused" and attempt.get("functionalGpExecuted") is False
    return True


def _journey(receipt: dict[str, Any], required: frozenset[str], mode: str,
             digest: str, earliest: datetime, latest: datetime) -> bool:
    """Evaluate the complete attempt ledger; Preview cells never count as GA."""
    cells = receipt.get("cells")
    if not isinstance(cells, list) or any(not isinstance(cell, dict) for cell in cells):
        return False
    selected = [cell for cell in cells if cell.get("cell") in required]
    if len(selected) != len(required) or {cell.get("cell") for cell in selected} != required:
        return False
    for cell in selected:
        attempts = cell.get("attempts")
        if (cell.get("mode") != mode or type(cell.get("attemptCount")) is not int
                or not isinstance(attempts, list) or len(attempts) not in (1, 2)
                or cell["attemptCount"] != len(attempts)):
            return False
        # Genuine-model qualification is attempt 1. A recorded retry, including an
        # infrastructure retry, stays in the ledger and does not make the cell pass.
        if mode == "genuine-model" and len(attempts) != 1:
            return False
        times = []
        for index, attempt in enumerate(attempts, 1):
            if not isinstance(attempt, dict):
                return False
            completed = _time(attempt.get("completedAt"), "journey attempt completedAt")
            times.append(completed)
            if (type(attempt.get("attempt")) is not int or attempt["attempt"] != index
                    or attempt.get("lockDigest") != digest or not earliest <= completed <= latest):
                return False
            if not _attempt_matches_profile(attempt, cell["cell"], mode):
                return False
            if index == len(attempts):
                if not _terminal_attempt_matches_profile(attempt, cell["cell"], mode):
                    return False
            elif attempt.get("status") != "fail" or attempt.get("failureAttribution") not in ("model", "infrastructure"):
                return False
        if times != sorted(times):
            return False
    return True


UPDATE_ROLLBACK_ACTUATORS = {
    ECS_POSTGRES_CELL: "honua-aws-ecs-alb",
    "aws-ecs/redis-off": "terraform-exact-apply",
    "aws-ecs/redis-on": "honua-aws-ecs-alb",
    "aws-serverless/redis-off": "honua-gitops-aws-lambda",
    "aws-serverless/redis-on": "honua-gitops-aws-lambda",
}


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def _update_rollback_target_images(lock_path: Path, manifest_path: Path) -> dict[str, str]:
    """Resolve deployment pins from the signed lock and its retained, hash-bound inputs."""
    lock = _load(lock_path, "selected lock")
    inputs = lock.get("sourceInputs")
    binding = inputs.get("platformManifest") if isinstance(inputs, dict) else None
    payload = manifest_path.read_bytes()
    if (not isinstance(binding, dict)
            or binding.get("sha256") != "sha256:" + hashlib.sha256(payload).hexdigest()):
        raise ReadinessError("selected lock does not bind the retained platform manifest")
    try:
        manifest = yaml.safe_load(payload)
    except yaml.YAMLError as exc:
        raise ReadinessError("retained platform manifest is invalid YAML") from exc
    components = manifest.get("components") if isinstance(manifest, dict) else None
    server = components.get("honua-server") if isinstance(components, dict) else None
    lock_components = lock.get("components")
    lock_server = lock_components.get("honua-server") if isinstance(lock_components, dict) else None
    artifacts = lock_server.get("artifacts") if isinstance(lock_server, dict) else None
    if not isinstance(server, dict) or not isinstance(artifacts, list):
        raise ReadinessError("candidate server image pins are missing")
    images = [artifact for artifact in artifacts if isinstance(artifact, dict) and artifact.get("kind") == "image"]
    ecs, lambda_mirror = server.get("digest"), server.get("awsLambdaEcrDigest")
    # The Lambda mirror pin is required only while a GA cell deploys it.
    needs_lambda = any(cell.startswith("aws-serverless/") for cell in GA_CELLS)
    if (len(images) != 1 or not _is_digest(ecs) or images[0].get("digest") != ecs
            or needs_lambda and not _is_digest(lambda_mirror)):
        raise ReadinessError("candidate ECS image or Lambda mirror pin is missing or inconsistent")
    return {cell: lambda_mirror if cell.startswith("aws-serverless/") else ecs for cell in GA_CELLS}


def _update_rollback(receipt: dict[str, Any], target_images: dict[str, str],
                     baseline_images: dict[str, str] | None = None) -> bool:
    """Refuse status-only/self-rollback proof; every GA cell binds its real actuator.

    Lock signatures and retained workflow artifact integrity are checked by the
    existing fetch/publication gates, not inferred from these claimed fields.
    """
    cells = receipt.get("cells")
    from_lock, to_lock = receipt.get("fromLockDigest"), receipt.get("toLockDigest")
    if (set(target_images) != GA_CELLS
            or not isinstance(cells, list) or any(not isinstance(cell, dict) for cell in cells)
            or receipt.get("updateStatus") != "pass" or receipt.get("rollbackStatus") != "pass"
            or not _is_digest(from_lock) or not _is_digest(to_lock)
            or from_lock == to_lock or to_lock != receipt.get("lockDigest")):
        return False
    if any(not isinstance(cell.get("prior"), dict) or not isinstance(cell.get("candidate"), dict)
           or cell["prior"].get("lockDigest") != from_lock or cell["candidate"].get("lockDigest") != to_lock for cell in cells):
        return False
    return _update_rollback_cells(cells, target_images, baseline_images)


def _update_rollback_observations(cell):
    """Require actual ordered A/B/A readback plus the concrete actuator identities."""
    prior, candidate, rows = cell.get("prior"), cell.get("candidate"), cell.get("observations")
    if not isinstance(prior, dict) or not isinstance(candidate, dict) or not isinstance(rows, list) or len(rows) != 3:
        return False
    before, after = cell["fromDigest"], cell["toDigest"]
    image_key = "lambdaImageDigest" if cell["cell"].startswith("aws-serverless/") else "imageDigest"
    for release, expected in ((prior, before), (candidate, after)):
        if (release.get(image_key) != expected or not _is_digest(release.get("imageDigest"))
                or image_key == "lambdaImageDigest" and not _is_digest(release.get("lambdaImageDigest"))
                or not _is_digest(release.get("manifestDigest"))
                or not isinstance(release.get("sourceRevision"), str)
                or re.fullmatch(r"[0-9a-f]{40}", release["sourceRevision"]) is None
                or release.get("schemaVersion") != cell["schemaBoundary"].get("schemaVersion")):
            return False
    if prior["sourceRevision"] == candidate["sourceRevision"] or prior["manifestDigest"] == candidate["manifestDigest"]:
        return False
    last_time, fixture, journal = None, None, None
    for row, phase, release, image in zip(rows, ("baseline", "candidate", "rollback"),
                                         (prior, candidate, prior), (before, after, before)):
        if not isinstance(row, dict):
            return False
        native, serving, schema = row.get("native"), row.get("servingFixture"), row.get("schemaJournal")
        timestamp = row.get("observedAt")
        if (row.get("phase") != phase or row.get("sourceRevision") != release["sourceRevision"]
                or type(timestamp) not in (int, float) or not math.isfinite(timestamp) or timestamp <= 0
                or last_time is not None and timestamp <= last_time
                or not isinstance(native, dict) or native.get("imageDigest") != image
                or native.get("kind") != ("lambda-alias" if cell["cell"].startswith("aws-serverless/") else "ecs-native-routing")
                or not isinstance(serving, dict) or serving.get("serviceId") != "e2e"
                or type(serving.get("layerId")) is not int or serving["layerId"] < 0
                or any(not isinstance(serving.get(key), str) or re.fullmatch(r"[0-9a-f]{64}", serving[key]) is None
                       for key in ("seedManifestSha256", "seedScriptSha256", "seedSqlSha256", "expectedFeaturesSha256"))
                or not isinstance(schema, dict) or schema.get("method") != "live-bidirectional-migration-plan"
                or type(schema.get("pendingScripts")) is not int or type(schema.get("extraScripts")) is not int
                or schema.get("pendingScripts") != 0 or schema.get("extraScripts") != 0
                or schema.get("readyForCoordinatedDeploy") is not True
                or schema.get("candidateImageDigest") != candidate.get("imageDigest")):
            return False
        if cell["cell"].startswith("aws-serverless/"):
            if not isinstance(native.get("version"), str) or not native["version"].isdigit() or int(native["version"]) < 1:
                return False
        elif type(native.get("taskCount")) is not int or native["taskCount"] < 1:
            return False
        if fixture is not None and (fixture != serving or journal != schema):
            return False
        last_time, fixture, journal = timestamp, serving, schema
    update, rollback = cell.get("updateOperation"), cell.get("rollbackOperation")
    if not isinstance(update, dict) or not isinstance(rollback, dict):
        return False
    if cell["actuator"] == "terraform-exact-apply":
        for operation, image in ((update, after), (rollback, before)):
            if (operation.get("actuator") != "terraform-exact-apply" or operation.get("status") != "applied"
                    or operation.get("imageDigest") != image or not _is_digest(operation.get("planSha256"))):
                return False
        return update["planSha256"] != rollback["planSha256"]
    for operation in (update, rollback):
        if (not isinstance(operation.get("operationId"), str) or not operation["operationId"].strip()
                or not isinstance(operation.get("observedRevision"), str) or not operation["observedRevision"].strip()
                or not _is_digest(operation.get("providerOperationIdSha256"))):
            return False
    if (update["operationId"] != rollback["operationId"] or update["observedRevision"] == rollback["observedRevision"]
            or update.get("status") not in ("Succeeded", "Observing", "Protected", "Reconciling")
            or rollback.get("status") != "RolledBack"):
        return False
    if cell["cell"].startswith("aws-serverless/"):
        versions = [r["native"]["version"] for r in rows]
        if versions != [rollback["observedRevision"], update["observedRevision"], rollback["observedRevision"]]:
            return False
    return True


def _update_rollback_job(cell, job, observation_names):
    if not isinstance(job, dict):
        return False
    states, events, output = job.get("terminalStates"), job.get("executionEvents"), job.get("output")
    if (not isinstance(job.get("jobId"), str) or not job["jobId"].strip()
            or job.get("initialState") != "running" or states != ["succeeded"]
            or type(job.get("attemptCount")) is not int or job["attemptCount"] != 1
            or not isinstance(events, dict) or type(events.get("started")) is not int or type(events.get("completed")) is not int
            or events.get("started") != 1 or events.get("completed") != 1
            or not isinstance(output, dict) or not _is_digest(output.get("sha256"))
            or not _is_digest(output.get("fixtureSha256")) or not output.get("oracle")):
        return False
    for name in observation_names:
        seen = cell.get(name)
        if (not isinstance(seen, dict) or seen.get("state") != "running"
                or seen.get("jobId") != job["jobId"] or type(seen.get("attemptCount")) is not int or seen.get("attemptCount") != 1):
            return False
    return True


def _update_rollback_execution(cell):
    if cell["cell"].endswith("redis-off"):
        refusals = cell.get("refusals")
        allowed = {"status", "outcome", "functionalGpExecuted", "code", "capability", "missingDependency"}
        jobs = ("inFlightJob", "rollbackInFlightJob", "jobBeforeUpdate", "jobAfterUpdate",
                "jobBeforeRollback", "jobAfterRollback")
        return (cell.get("executionOutcome") == "refused" and cell.get("functionalGpExecuted") is False
                and all(key not in cell for key in jobs)
                and isinstance(refusals, list) and len(refusals) == HISTORICAL_UPDATE_ROLLBACK_REFUSAL_COUNT
                and all(isinstance(r, dict) and set(r) == allowed and r.get("status") == "pass"
                        and r.get("outcome") == "refused" and r.get("functionalGpExecuted") is False
                        and r.get("code") == "dependency-unavailable" and r.get("capability") == "jobs.runner"
                        and r.get("missingDependency") == "redis" for r in refusals))
    update, rollback = cell.get("inFlightJob"), cell.get("rollbackInFlightJob")
    return (cell.get("executionOutcome") == "succeeded" and cell.get("functionalGpExecuted") is True
            and _update_rollback_job(cell, update, ("jobBeforeUpdate", "jobAfterUpdate"))
            and _update_rollback_job(cell, rollback, ("jobBeforeRollback", "jobAfterRollback"))
            and (cell["cell"] != ECS_POSTGRES_CELL or update["jobId"] != rollback["jobId"]))


def _update_rollback_cells(cells, target_images, baseline_images=None):
    """Shared structural execution floor; a rehearsal has no lock-binding or promotion credit."""
    if not isinstance(cells, list) or any(not isinstance(cell, dict) for cell in cells):
        return False
    names = [cell.get("cell") for cell in cells]
    if (not names or any(not isinstance(name, str) or name not in UPDATE_ROLLBACK_ACTUATORS for name in names)
            or len(names) != len(set(names)) or set(names) != set(target_images)):
        return False
    for cell in cells:
        before, after = cell.get("fromDigest"), cell.get("toDigest")
        boundary = cell.get("schemaBoundary")
        if (cell.get("updateStatus") != "pass" or cell.get("rollbackStatus") != "pass"
                or cell.get("actuator") != UPDATE_ROLLBACK_ACTUATORS[cell["cell"]]
                or not _is_digest(before) or not _is_digest(after) or before == after
                or after != target_images.get(cell["cell"])
                or (baseline_images is not None and before != baseline_images.get(cell["cell"]))
                or not isinstance(boundary, dict)):
            return False
        if (cell.get("cleanup", {}).get("status") != "pass" or cell.get("cost", {}).get("status") != "pass"
                or boundary.get("status") != "pass"
                or boundary.get("outcome") not in ("serving", "refused-cleanly")
                or not isinstance(boundary.get("schemaVersion"), str) or not boundary["schemaVersion"].strip()
                or boundary.get("imageDigest") != before):
            return False
        if not _update_rollback_execution(cell):
            return False
        if not _update_rollback_observations(cell):
            return False
        if boundary["outcome"] == "refused-cleanly" and (
                not isinstance(boundary.get("reasonCode"), str) or not boundary["reasonCode"].strip()):
            return False
    return True


def _canary_key(run: dict[str, Any], field: str) -> tuple[str, datetime, Any, Any]:
    """Identity of one canary observation; the ledger may carry integer run ids and extra fields."""
    return (_run_id(run.get("runId"), f"{field} runId"), _time(run.get("completedAt"), f"{field} completedAt"),
            run.get("status"), run.get("lockDigest"))


def _journey_credit(receipt, required, journey_ok):
    gp_credit, operate_credit, excluded = [], [], []
    false_claim = False
    for cell in receipt.get("cells") or []:
        label, gp, operate, denied, claimed = journey_cell_credit(cell)
        if not isinstance(label, str):
            false_claim = True
            continue
        if journey_ok and label in required:
            if gp:
                gp_credit.append(label)
            if operate:
                operate_credit.append(label)
        if denied:
            excluded.append(label)
        false_claim |= claimed
    return gp_credit, operate_credit, excluded, false_claim


def _candidate_evidence_ok(name, receipt, policy, candidate_files):
    if name not in ("ecs-certification", "update-rollback"):
        return True
    target_images = _update_rollback_target_images(*candidate_files)
    if name == "ecs-certification":
        image = target_images.get(ECS_POSTGRES_CELL)
        return (receipt.get("cell") == ECS_POSTGRES_CELL and bool(image)
                and receipt.get("candidateImageDigest") == image and _completed_postgres_workflow(receipt))
    if policy["name"] != "patch":
        return _update_rollback(receipt, target_images)
    baseline = policy["baselineRoot"]
    baseline_images = _update_rollback_target_images(baseline / "platform-lock.json", baseline / "platform-manifest.yaml")
    return (receipt.get("fromLockDigest") == policy["baselineDigest"]
            and _update_rollback(receipt, target_images, baseline_images))


def evaluate(
    record: dict[str, Any], *, lock_path: Path, evidence_dir: Path,
    lock_history: Path | None = None, now: datetime,
) -> tuple[dict[str, Any], list[str]]:
    # lock_history is accepted for old callers, but repository history does not
    # reset a burn. lock_path must be the selected lock's retained exact bytes.
    checks: dict[str, dict[str, Any]] = {}
    failures: list[str] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks[name] = {"status": "pass" if passed else "fail", "detail": detail}
        if not passed:
            failures.append(f"{name}: {detail}")

    check("record-schema", record.get("schemaVersion") == "promotion-evidence.v1",
          f"schemaVersion={record.get('schemaVersion')!r}")
    label = record.get("platformLabel")
    check("platform-label", isinstance(label, str) and bool(re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?-rc\.[1-9][0-9]*", label or "")),
          f"platformLabel={label!r}")
    lock = record.get("lock") if isinstance(record.get("lock"), dict) else {}
    digest = lock.get("digest")
    actual_digest = _digest(lock_path)
    check("lock-digest", isinstance(digest, str) and SHA256_RE.fullmatch(digest) is not None and digest == actual_digest,
          f"recorded={digest!r}; selected={actual_digest}")
    from patch_promotion_policy import profile, reused_receipt
    policy = profile(record, _load(lock_path, "selected lock"), evidence_dir)
    burn_start = _time(lock.get("burnStartedAt"), "lock.burnStartedAt")
    age = now - burn_start
    check("burn-duration", age >= timedelta(hours=policy["hours"]),
          f"lock burn age is {age.total_seconds() / 3600:.2f}h; required at least {policy['hours']}h")

    trains = record.get("strictTrains")
    rc_run_id = _run_id(record.get("rcTrainRunId"), "rcTrainRunId")
    train_ok = isinstance(trains, list) and len(trains) == 1 and isinstance(trains[0], dict)
    train_time = burn_start
    report: dict[str, Any] = {}
    if train_ok:
        row = trains[0]
        run_id = _run_id(row.get("runId"), "minting train runId")
        train_time = _time(row.get("completedAt"), "minting train completedAt")
        try:
            root = evidence_dir / "trains" / run_id
            report = _load(root / "gate-report.json", "minting train receipt")
            metadata = _load(root / "run.json", "minting train metadata")
            binding = report.get("candidate", {}).get("train", {})
            # Report freshness is checked at minting, rather than expiring the
            # certification itself before the mandated 48-hour burn can finish.
            from candidate_binding import validate_live_report
            valid_report, _ = validate_live_report(report, now=train_time)
            train_ok = (valid_report and str(binding.get("runId")) == run_id
                        and _digest(root / "platform-lock.json") == digest
                        and row.get("lockDigest") == digest and row.get("status") == "pass"
                        and metadata.get("updated_at") == row.get("completedAt")
                        and metadata.get("status") == "completed" and metadata.get("conclusion") == "success"
                        and train_time <= burn_start)
        except (ReadinessError, OSError, AttributeError):
            train_ok = False
    check("minting-train", train_ok, "one passing strict train minted the selected lock before burn start")
    check("exact-rc", bool(train_ok and str(trains[0].get("runId")) == rc_run_id),
          f"promotion source run {rc_run_id} must be the minting train")

    declarations = record.get("evidenceClasses")
    declaration_ok = (isinstance(declarations, dict)
                      and all(isinstance(key, str) and re.fullmatch(r"[a-z][a-z0-9-]*", key)
                              and value in ("nightly", "qualifying") for key, value in declarations.items())
                      and all(declarations.get(key) == value for key, value in EVIDENCE_CLASSES.items()))
    declarations = declarations if isinstance(declarations, dict) else {}
    gp_credit, operate_credit, excluded, false_claim = [], [], [], False
    rows = record.get("evidence")
    rows = rows if isinstance(rows, list) else []
    classes = [row.get("class") for row in rows if isinstance(row, dict)]
    consumed = report.get("evidenceClasses")
    declaration_ok &= (len(classes) == len(rows) and all(isinstance(key, str) for key in classes)
                       and len(set(classes)) == len(classes) and set(classes) == set(declarations)
                       and isinstance(consumed, list) and all(isinstance(key, str) for key in consumed)
                       and len(set(consumed)) == len(consumed)
                       and set(consumed) == {key for key, tier in declarations.items() if tier == "nightly"})
    check("evidence-declarations", bool(declaration_ok),
          "every consumed class is declared nightly or qualifying; all R21 classes are required")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("class"), str):
            continue
        name = row["class"]
        ok = name in declarations and bool(re.fullmatch(r"[a-z][a-z0-9-]*", name))
        detail = "passing retained workflow receipt, bound to this lock, fresh, and bounded by its class policy maximum"
        detail += EVIDENCE_DETAILS.get(name, "")
        try:
            run_id = _run_id(row.get("runId"), f"{name} runId")
            completed = _time(row.get("completedAt"), f"{name} completedAt")
            if not ok:
                raise ReadinessError("undeclared evidence class")
            root = evidence_dir / "evidence" / name / run_id
            receipt = _load(root / "receipt.json", name)
            metadata = _load(root / "run.json", f"{name} metadata")
            expiry = _time(receipt.get("freshUntil"), f"{name} freshUntil")
            tier = declarations[name]
            reused = reused_receipt(name, row, receipt, metadata, policy, now)
            bound_digest = reused or digest
            ok &= (row.get("status") == receipt.get("status") == "pass"
                   and row.get("lockDigest") == receipt.get("lockDigest") == bound_digest
                   and receipt.get("class") == name and receipt.get("kind") == tier
                   and str(receipt.get("runId")) == run_id
                   and receipt.get("completedAt") == row.get("completedAt")
                   and metadata.get("status") == "completed" and metadata.get("conclusion") == "success"
                   and completed <= now <= expiry and expiry > completed)
            if tier == "nightly":
                ok &= (run_id == rc_run_id and completed <= train_time
                       and _time(metadata.get("created_at", metadata.get("updated_at")), "run created_at")
                       <= completed <= _time(metadata.get("updated_at"), "run updated_at"))
                earliest, latest = train_time - timedelta(hours=24), completed
            else:
                ok &= (completed <= now if reused else burn_start <= completed <= now) and row.get("completedAt") == metadata.get("updated_at")
                earliest, latest = burn_start, completed
            ok &= name in MAX_FRESHNESS and expiry - completed <= MAX_FRESHNESS.get(name, timedelta(0))
            if name in JOURNEYS:
                mode, required = JOURNEYS[name]
                journey_ok = _journey(receipt, required, mode, digest, earliest, latest)
                ok &= journey_ok
                if name in ("nightly-model-journey", "genuine-model-journey"):
                    gp, operate, denied, claimed = _journey_credit(receipt, required, journey_ok)
                    gp_credit.extend(gp)
                    operate_credit.extend(operate)
                    excluded.extend(denied)
                    false_claim |= claimed
            ok &= _candidate_evidence_ok(
                name, receipt, policy, (lock_path, evidence_dir / "trains" / rc_run_id / "platform-manifest.yaml"))
        except (ReadinessError, OSError, TypeError):
            ok = False
        check(f"evidence:{name}", bool(ok), detail)

    overlap = set(gp_credit) & set(excluded) or set(operate_credit) & set(excluded)
    check("gp-operate-credit", not false_claim and not overlap,
          "a cell with functionalGpExecuted false, or only serving plus refusal, does not cover GP or operate")

    canaries = record.get("demoCanaries")
    if not isinstance(canaries, list):
        raise ReadinessError("demoCanaries must be an array")
    required_canaries = policy["canaries"]
    canary_ok = len(canaries) == required_canaries
    times: list[datetime] = []
    ids: list[str] = []
    for row in canaries:
        if not isinstance(row, dict):
            canary_ok = False
            continue
        run_id = _run_id(row.get("runId"), "canary runId")
        completed = _time(row.get("completedAt"), "canary completedAt")
        ids.append(run_id)
        times.append(completed)
        try:
            root = evidence_dir / "canaries" / run_id
            receipt = _load(root / "live-canary-evidence.json", f"canary {run_id}")
            metadata = _load(root / "run.json", f"canary {run_id} metadata")
            canary_ok &= (row.get("status") == receipt.get("status") == "pass"
                          and row.get("lockDigest") == receipt.get("candidateLock", {}).get("digest") == digest
                          and str(receipt.get("runId")) == run_id
                          and metadata.get("updated_at") == row.get("completedAt")
                          and metadata.get("status") == "completed" and metadata.get("conclusion") == "success")
        except (ReadinessError, AttributeError):
            canary_ok = False
    canary_ok &= len(set(ids)) == len(ids)
    if len(times) == required_canaries:
        canary_ok &= times == sorted(times) and times[0] >= burn_start
        canary_ok &= all(timedelta(hours=5, minutes=30) <= b - a <= CANARY_SLOT
                         for a, b in zip(times, times[1:]))
        canary_ok &= timedelta(0) <= now - times[-1] <= CANARY_SLOT
    # The fetcher supplies the complete observed canary ledger, including failed
    # runs and their lock bindings. A record cannot omit a failure of this lock, and
    # it cannot move burnStartedAt past one: the scan starts at the minting train's
    # completion, which the record does not control.
    burn_detail = "no failed or incomplete canary of this lock, or unattributed failure, since minting"
    start_ok = False
    try:
        sequence = _load(evidence_dir / "canary-sequence.json", "complete canary sequence")
        runs = sequence.get("runs")
        if not isinstance(runs, list) or sequence.get("lockDigest") != digest:
            raise ReadinessError("missing lock-bound canary sequence")
        observed = []
        burn_ok = True
        for run in runs:
            if not isinstance(run, dict):
                raise ReadinessError("malformed canary sequence")
            key = _canary_key(run, "observed canary")
            completed, status, bound = key[1:]
            if completed > now:
                continue
            if bound == digest:
                observed.append(key)
                if status != "pass":
                    burn_ok = False
                    burn_detail = f"canary {key[0]} of this lock did not pass; the lock's burn has ended"
            elif not (isinstance(bound, str) and SHA256_RE.fullmatch(bound)):
                # A canary that fails before it reads its lock cannot be attributed to another
                # lock, so it counts against every lock that was minted before it ran.
                if status != "pass" and completed >= train_time:
                    burn_ok = False
                    burn_detail = f"canary {key[0]} did not pass and recorded no lock digest; it is unattributable"
        observed.sort(key=lambda key: key[1])
        observed_ids = [key[0] for key in observed]
        burn_ok &= len(set(observed_ids)) == len(observed_ids)
        selected = [_canary_key(row, "canary") for row in canaries if isinstance(row, dict)]
        canary_ok &= len(observed) >= required_canaries and observed[-required_canaries:] == selected
        # The lock is deployed when burn starts, so its first canary follows within one slot.
        # A burn start claimed earlier than that would shorten the real burn.
        start_ok = bool(observed) and observed[0][1] - burn_start <= CANARY_SLOT
    except (ReadinessError, OSError):
        burn_ok = canary_ok = False
        burn_detail = "complete lock-bound canary sequence is missing or malformed"
    check("burn-start", start_ok,
          "the lock's first observed canary completed no more than 6h30m after the recorded burn start")
    check("lock-burn-health", bool(burn_ok), burn_detail)
    check("demo-canaries", bool(canary_ok),
          f"{required_canaries} consecutive passing lock-bound 6-hour canaries, latest no more than 6.5h old")
    decision = {
        "schemaVersion": "promotion-readiness.v1", "platformLabel": label,
        "lockDigest": actual_digest, "rcTrainRunId": rc_run_id, "profile": policy["name"],
        "evaluatedAt": now.isoformat().replace("+00:00", "Z"),
        "status": "pass" if not failures else "refused", "checks": checks,
        "gpOperateCredit": {"gp": sorted(set(gp_credit)), "operate": sorted(set(operate_credit)),
                            "excluded": sorted(set(excluded))},
    }
    return decision, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", required=True, type=Path)
    parser.add_argument("--lock", required=True, type=Path)
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--lock-history", type=Path, help="Legacy input; trunk history never resets a lock burn")
    parser.add_argument("--now")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args(argv)
    try:
        now = _time(args.now, "now") if args.now else datetime.now(timezone.utc)
        decision, failures = evaluate(_load(args.record, "promotion record"), lock_path=args.lock,
                                      evidence_dir=args.evidence_dir, lock_history=args.lock_history, now=now)
    except (ReadinessError, OSError, TypeError) as exc:
        decision, failures = {"schemaVersion": "promotion-readiness.v1", "status": "refused",
                              "checks": {"record": {"status": "fail", "detail": str(exc)}}}, [str(exc)]
    args.out.write_text(json.dumps(decision, indent=2) + "\n", encoding="utf-8")
    for name, result in decision["checks"].items():
        print(f"{result['status'].upper():7} {name}: {result['detail']}")
    if failures:
        print("REFUSED: promotion conditions are incomplete or invalid")
        return 1
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as stream:
            stream.write(f"rc_train_run_id={decision['rcTrainRunId']}\n")
            stream.write(f"lock_digest={decision['lockDigest']}\n")
    print("PASS: promotion conditions hold for the exact recorded RC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
