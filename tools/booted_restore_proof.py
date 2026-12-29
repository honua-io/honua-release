#!/usr/bin/env python3
"""Fail-closed verifier for a restore drill whose restored database a Honua server was started on."""
from __future__ import annotations

import math
from typing import Any

from cfn_drill_proof import (
    DIGEST_RE,
    RECOVERY_ROW,
    Candidate,
    receipt,
    require,
    require_true,
    run_verifier,
    section,
    verifier_parser,
    verify_drill,
)

SCHEMA_BOOTED_PROOF = "honua.cfn-upgrade-dr-proof/v2"
RESTORE_ROW = "operates-restore"
MAX_RTO_SECONDS = 900
BOOT_CHECKS = ("restoredDbConnected", "restoredObjectStorageConnected", "readSmokePassed", "writeSmokePassed",
               "priorCredentialsInvalidated", "priorSessionsInvalidated")
RESTORE_CHECKS = ("snapshotRestored", "tempInstanceDeleted", "snapshotDeleted")


def is_duration(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def verify_same_digest(document: dict[str, Any], names: tuple[str, str], what: str) -> None:
    before, after = (str(document.get(name) or "") for name in names)
    require(DIGEST_RE.fullmatch(before) and after == before, f"{what} are missing or mismatched")


def verify_database(restore: dict[str, Any], max_rto_seconds: int) -> None:
    require(restore.get("status") == "PASS", "rdsRestore.status: the restore did not pass")
    rto = restore.get("rtoSeconds")
    require(is_duration(rto) and rto <= max_rto_seconds, f"rdsRestore.rtoSeconds: {rto!r} exceeds ceiling {max_rto_seconds}s")
    recovery = restore.get("serviceRecoverySeconds")
    require(is_duration(recovery) and recovery >= rto,
            "rdsRestore.serviceRecoverySeconds: must cover the database restore")
    count = restore.get("preSnapshotFeatureCount")
    require(type(count) is int and count > 0 and restore.get("postRestoreFeatureCount") == count,
            "rdsRestore: feature counts are missing or mismatched")
    verify_same_digest(restore, ("preSnapshotChecksum", "postRestoreChecksum"), "rdsRestore: feature checksums")
    require_true(restore, RESTORE_CHECKS, "rdsRestore")
    require(str(restore.get("restoredInstanceId") or "").strip(), "rdsRestore.restoredInstanceId: required")


def verify_server(boot: dict[str, Any], restored_instance_id: str, candidate: Candidate) -> None:
    require(boot.get("status") == "PASS", "serverBoot.status: data-only restore rejected; server boot must PASS")
    require(boot.get("bootedAgainstRestoredInstanceId") == restored_instance_id,
            "serverBoot.bootedAgainstRestoredInstanceId: must match restored RDS instance")
    require(boot.get("runningDigestObserved") == candidate.arm64_digest,
            "serverBoot.runningDigestObserved: the restored server does not run the candidate")
    require_true(boot, BOOT_CHECKS, "serverBoot")
    require(boot.get("readinessHttpStatus") == 200, "serverBoot.readinessHttpStatus: expected HTTP 200")
    verify_same_digest(boot, ("objectStorageChecksumBefore", "objectStorageChecksumAfter"),
                       "serverBoot: object-storage checksums")


def verify_booted_proof(proof: Any, candidate: Candidate, max_rto_seconds: int = MAX_RTO_SECONDS) -> None:
    verify_drill(proof, candidate, SCHEMA_BOOTED_PROOF)
    restore = section(proof, "rdsRestore")
    verify_database(restore, max_rto_seconds)
    verify_server(section(proof, "serverBoot"), restore["restoredInstanceId"], candidate)


def build_booted_receipts(proof: Any, candidate: Candidate) -> list[dict[str, Any]]:
    """The restore receipt, and the time from asking for the restore to a server that answers with the data."""
    verify_booted_proof(proof, candidate)
    restore = proof["rdsRestore"]
    return [
        {**receipt(proof, candidate, RESTORE_ROW), "rtoSeconds": restore["rtoSeconds"],
         "assertions": {"producerPassed": True, "live": True, "rdsRestore": True, "serverBootVerified": True,
                        "credentialsInvalidated": True, "architecture": "arm64"}},
        {**receipt(proof, candidate, RECOVERY_ROW), "unit": "minutes",
         "value": round(restore["serviceRecoverySeconds"] / 60.0, 4),
         "assertions": {"live": True, "releaseNotesReported": True}},
    ]


def main(argv: list[str] | None = None) -> int:
    return run_verifier(verifier_parser(__doc__).parse_args(argv), build_booted_receipts)


if __name__ == "__main__":
    raise SystemExit(main())
