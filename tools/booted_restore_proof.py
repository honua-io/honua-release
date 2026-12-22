#!/usr/bin/env python3
"""Fail-closed verifier for booted DR restore drills and rc.2-to-rc.3 snapshot-restore reverts."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from run_cfn_upgrade_dr_drill import (  # noqa: E402
    DEFAULT_MAX_RTO_SECONDS,
    DIGEST_RE,
    SCHEMA_RECEIPT,
    STACK_RE,
    DrillIdentity,
    utc_now_iso,
    validate_identity,
    write_receipts,
)

SCHEMA_BOOTED_PROOF = "honua.cfn-upgrade-dr-proof/v2"
RC2_TO_RC3_PATH = "rc.2-to-rc.3"
RC2_TO_RC3_INCOMPATIBLE_MIGRATIONS = frozenset({237, 260})


class BootedRestoreError(ValueError):
    """Raised when a booted DR restore proof fails closed."""


def _require_dict(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BootedRestoreError(f"{path}: expected object")
    return value


def _require_true(obj: dict[str, Any], key: str, path: str) -> None:
    if obj.get(key) is not True:
        raise BootedRestoreError(f"{path}.{key}: must be true")


def _verify_rds_restore(rds: dict[str, Any], max_rto_seconds: int) -> None:
    if rds.get("status") != "PASS":
        raise BootedRestoreError("rdsRestore.status: must be PASS")
    rto = rds.get("rtoSeconds")
    if isinstance(rto, bool) or not isinstance(rto, (int, float)) or not math.isfinite(rto) or not 0 < rto <= max_rto_seconds:
        raise BootedRestoreError(f"rdsRestore.rtoSeconds: {rto!r} exceeds ceiling {max_rto_seconds}s")
    pre_count = rds.get("preSnapshotFeatureCount")
    post_count = rds.get("postRestoreFeatureCount")
    if type(pre_count) is not int or pre_count <= 0 or post_count != pre_count:
        raise BootedRestoreError("rdsRestore: feature counts missing or mismatched")
    pre_hash = str(rds.get("preSnapshotChecksum") or "")
    post_hash = str(rds.get("postRestoreChecksum") or "")
    if not DIGEST_RE.fullmatch(pre_hash) or post_hash != pre_hash:
        raise BootedRestoreError("rdsRestore: feature checksums missing or mismatched")
    for key in ("snapshotRestored", "tempInstanceDeleted", "snapshotDeleted"):
        _require_true(rds, key, "rdsRestore")
    if not isinstance(rds.get("restoredInstanceId"), str) or not rds["restoredInstanceId"].strip():
        raise BootedRestoreError("rdsRestore.restoredInstanceId: required nonempty string")


def _verify_server_boot(boot: dict[str, Any], restored_instance_id: str) -> None:
    if boot.get("status") != "PASS":
        raise BootedRestoreError("serverBoot.status: data-only restore rejected; server boot must PASS")
    if boot.get("bootedAgainstRestoredInstanceId") != restored_instance_id:
        raise BootedRestoreError("serverBoot.bootedAgainstRestoredInstanceId: must match restored RDS instance")
    for key in (
        "restoredDbConnected",
        "restoredObjectStorageConnected",
        "readSmokePassed",
        "writeSmokePassed",
        "priorCredentialsInvalidated",
        "priorSessionsInvalidated",
    ):
        _require_true(boot, key, "serverBoot")
    if boot.get("readinessHttpStatus") != 200:
        raise BootedRestoreError("serverBoot.readinessHttpStatus: expected HTTP 200")
    before = str(boot.get("objectStorageChecksumBefore") or "")
    after = str(boot.get("objectStorageChecksumAfter") or "")
    if not DIGEST_RE.fullmatch(before) or after != before:
        raise BootedRestoreError("serverBoot: object-storage checksums missing or mismatched")


def _verify_cleanup(cleanup: dict[str, Any]) -> None:
    _require_true(cleanup, "alwaysRan", "cleanup")
    for key in ("leakedStacks", "leakedSnapshots"):
        if type(cleanup.get(key)) is not int or cleanup[key] != 0:
            raise BootedRestoreError(f"cleanup.{key}: expected 0 leaked resources")


def _verify_rc2_to_rc3_revert(proof: dict[str, Any]) -> None:
    if proof.get("upgradePath") != RC2_TO_RC3_PATH:
        return
    section = _require_dict(proof.get("rc2ToRc3Restore"), "rc2ToRc3Restore")
    for key in (
        "imageRevertBlockedBySchema",
        "snapshotRestoreRevertPassed",
        "twoStepAppliesFromBaselineForward",
    ):
        _require_true(section, key, "rc2ToRc3Restore")
    migrations = section.get("incompatibleMigrations")
    if not isinstance(migrations, list) or not all(type(m) is int for m in migrations):
        raise BootedRestoreError("rc2ToRc3Restore.incompatibleMigrations: expected integer list")
    missing = sorted(RC2_TO_RC3_INCOMPATIBLE_MIGRATIONS - set(migrations))
    if missing:
        raise BootedRestoreError(
            "rc2ToRc3Restore.incompatibleMigrations: missing reader-incompatible migration(s): "
            + ", ".join(str(m) for m in missing)
        )


def verify_booted_proof(proof: Any, identity: DrillIdentity, max_rto_seconds: int) -> None:
    validate_identity(identity)
    doc = _require_dict(proof, "proof")
    if doc.get("schema") != SCHEMA_BOOTED_PROOF:
        raise BootedRestoreError(f"proof.schema: expected {SCHEMA_BOOTED_PROOF}")
    if doc.get("cpuArchitecture") != "ARM64":
        raise BootedRestoreError("proof.cpuArchitecture: expected ARM64")
    if doc.get("redis") is not False:
        raise BootedRestoreError("proof.redis: expected false")
    if not STACK_RE.fullmatch(str(doc.get("stackName") or "")):
        raise BootedRestoreError("proof.stackName: expected honua-gate-* stack name")
    if (doc.get("serverSha") != identity.server_sha
            or doc.get("imageDigest") != identity.server_digest
            or doc.get("arm64Digest") != identity.arm64_digest
            or doc.get("platformLockDigest") != identity.platform_lock_digest):
        raise BootedRestoreError("proof: candidate identity mismatch")
    if doc.get("skipped") is True or doc.get("status") != "PASS":
        raise BootedRestoreError("proof: drill did not complete with PASS status")
    rds = _require_dict(doc.get("rdsRestore"), "rdsRestore")
    _verify_rds_restore(rds, max_rto_seconds)
    boot = _require_dict(doc.get("serverBoot"), "serverBoot")
    _verify_server_boot(boot, rds["restoredInstanceId"])
    _verify_cleanup(_require_dict(doc.get("cleanup"), "cleanup"))
    _verify_rc2_to_rc3_revert(doc)


def build_booted_receipts(proof: Any, identity: DrillIdentity, max_rto_seconds: int) -> list[dict[str, Any]]:
    verify_booted_proof(proof, identity, max_rto_seconds)
    emitted_at = utc_now_iso()
    rto_seconds = proof["rdsRestore"]["rtoSeconds"]
    common = {
        "schema": SCHEMA_RECEIPT,
        "status": "PASS",
        "serverSha": identity.server_sha,
        "imageDigest": identity.server_digest,
        "platformLockDigest": identity.platform_lock_digest,
        "observedAt": emitted_at,
        "sourceObservedAt": str(proof.get("observedAt") or emitted_at),
        "stackName": str(proof["stackName"]),
    }
    restore = {
        **common,
        "row": "operates-restore",
        "rtoSeconds": rto_seconds,
        "assertions": {
            "producerPassed": True,
            "live": True,
            "rdsRestore": True,
            "serverBootVerified": True,
            "credentialsInvalidated": True,
            "architecture": "arm64",
        },
    }
    recovery = {
        **common,
        "row": "recovery-operates-restore",
        "value": round(rto_seconds / 60.0, 4),
        "unit": "minutes",
        "assertions": {"live": True, "releaseNotesReported": True},
    }
    return [restore, recovery]


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-sha", required=True)
    parser.add_argument("--server-digest", required=True)
    parser.add_argument("--arm64-digest", required=True)
    parser.add_argument("--prior-server-digest", required=True)
    parser.add_argument("--platform-lock-digest", required=True)
    parser.add_argument("--max-rto-seconds", type=int, default=DEFAULT_MAX_RTO_SECONDS)
    parser.add_argument("--proof", type=Path, required=True)
    parser.add_argument("--receipts-out", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    identity = DrillIdentity(
        args.server_sha,
        args.server_digest,
        args.arm64_digest,
        args.prior_server_digest,
        args.platform_lock_digest,
    )
    try:
        proof = json.loads(args.proof.read_text(encoding="utf-8"))
        write_receipts(build_booted_receipts(proof, identity, args.max_rto_seconds), args.receipts_out)
    except (BootedRestoreError, OSError, ValueError) as exc:
        print(f"booted-restore FAIL: {exc}", file=sys.stderr)
        return 1
    print("booted-restore PASS: server boot, checksum parity, credential invalidation, and cleanup verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
