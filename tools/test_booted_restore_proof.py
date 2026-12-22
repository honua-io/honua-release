"""Offline fail-closed tests for booted DR restore proofs and rc.2-to-rc.3 revert checks."""
from __future__ import annotations

import copy
import json

import pytest

import booted_restore_proof as booted
import run_cfn_upgrade_dr_drill as drill

SHA = "a" * 40
INDEX_DIGEST = "sha256:" + "1" * 64
ARM64_DIGEST = "sha256:" + "2" * 64
PRIOR_DIGEST = "sha256:" + "3" * 64
LOCK_DIGEST = "sha256:" + "4" * 64
CHECKSUM = "sha256:" + "5" * 64
OBJ_CHECKSUM = "sha256:" + "6" * 64

IDENTITY = drill.DrillIdentity(
    server_sha=SHA,
    server_digest=INDEX_DIGEST,
    arm64_digest=ARM64_DIGEST,
    prior_server_digest=PRIOR_DIGEST,
    platform_lock_digest=LOCK_DIGEST,
)


def _valid_v2_proof() -> dict:
    return {
        "schema": booted.SCHEMA_BOOTED_PROOF,
        "status": "PASS",
        "skipped": False,
        "observedAt": "2026-12-21T16:00:00Z",
        "stackName": "honua-gate-dr-99-1",
        "region": "us-east-1",
        "cpuArchitecture": "ARM64",
        "redis": False,
        "upgradePath": "rc.2-to-rc.3",
        "serverSha": SHA,
        "imageDigest": INDEX_DIGEST,
        "arm64Digest": ARM64_DIGEST,
        "priorServerDigest": PRIOR_DIGEST,
        "platformLockDigest": LOCK_DIGEST,
        "rdsRestore": {
            "status": "PASS",
            "rtoSeconds": 380.0,
            "restoredInstanceId": "honua-gate-dr-99-rst-abcd1234",
            "snapshotRestored": True,
            "preSnapshotFeatureCount": 42,
            "postRestoreFeatureCount": 42,
            "preSnapshotChecksum": CHECKSUM,
            "postRestoreChecksum": CHECKSUM,
            "tempInstanceDeleted": True,
            "snapshotDeleted": True,
        },
        "serverBoot": {
            "status": "PASS",
            "bootedAgainstRestoredInstanceId": "honua-gate-dr-99-rst-abcd1234",
            "restoredDbConnected": True,
            "restoredObjectStorageConnected": True,
            "readinessHttpStatus": 200,
            "readSmokePassed": True,
            "writeSmokePassed": True,
            "objectStorageChecksumBefore": OBJ_CHECKSUM,
            "objectStorageChecksumAfter": OBJ_CHECKSUM,
            "priorCredentialsInvalidated": True,
            "priorSessionsInvalidated": True,
        },
        "cleanup": {
            "alwaysRan": True,
            "leakedStacks": 0,
            "leakedSnapshots": 0,
        },
        "rc2ToRc3Restore": {
            "imageRevertBlockedBySchema": True,
            "incompatibleMigrations": [237, 260],
            "snapshotRestoreRevertPassed": True,
            "twoStepAppliesFromBaselineForward": True,
        },
    }


def test_valid_booted_restore_proof_emits_receipts(tmp_path):
    proof_path = tmp_path / "proof.json"
    receipts_dir = tmp_path / "receipts"
    proof_path.write_text(json.dumps(_valid_v2_proof()), encoding="utf-8")
    rc = booted.main([
        "--server-sha", SHA,
        "--server-digest", INDEX_DIGEST,
        "--arm64-digest", ARM64_DIGEST,
        "--prior-server-digest", PRIOR_DIGEST,
        "--platform-lock-digest", LOCK_DIGEST,
        "--proof", str(proof_path),
        "--receipts-out", str(receipts_dir),
    ])
    assert rc == 0
    restore = json.loads((receipts_dir / "operates-restore.json").read_text(encoding="utf-8"))
    assert restore["assertions"]["serverBootVerified"] is True
    assert restore["assertions"]["credentialsInvalidated"] is True
    assert restore["priorServerDigest"] == PRIOR_DIGEST
    assert restore["rtoSeconds"] == 380.0


@pytest.mark.parametrize(("mutate", "match"), [
    (lambda d: d.pop("serverBoot"), "serverBoot: expected object"),
    (lambda d: d["serverBoot"].update(status="SKIPPED"), "data-only restore rejected"),
    (lambda d: d["serverBoot"].update(bootedAgainstRestoredInstanceId="other-db"), "must match restored"),
    (lambda d: d["serverBoot"].update(restoredDbConnected=False), "restoredDbConnected"),
    (lambda d: d["serverBoot"].update(restoredObjectStorageConnected=False), "restoredObjectStorageConnected"),
    (lambda d: d["serverBoot"].update(readinessHttpStatus=503), "HTTP 200"),
    (lambda d: d["serverBoot"].update(readSmokePassed=False), "readSmokePassed"),
    (lambda d: d["serverBoot"].update(writeSmokePassed=False), "writeSmokePassed"),
    (lambda d: d["serverBoot"].update(objectStorageChecksumAfter="sha256:" + "f" * 64), "object-storage checksums"),
    (lambda d: d["serverBoot"].update(priorCredentialsInvalidated=False), "priorCredentialsInvalidated"),
    (lambda d: d["serverBoot"].update(priorSessionsInvalidated=False), "priorSessionsInvalidated"),
    (lambda d: d["rdsRestore"].update(rtoSeconds=901), "exceeds ceiling"),
    (lambda d: d["rdsRestore"].update(rtoSeconds=True), "exceeds ceiling"),
    (lambda d: d["rdsRestore"].update(postRestoreChecksum="sha256:" + "0" * 64), "feature checksums"),
    (lambda d: d["cleanup"].update(alwaysRan=False), "alwaysRan"),
    (lambda d: d["cleanup"].update(leakedStacks=1), "leakedStacks"),
    (lambda d: d["cleanup"].update(leakedSnapshots=2), "leakedSnapshots"),
    (lambda d: d["rc2ToRc3Restore"].update(imageRevertBlockedBySchema=False), "imageRevertBlockedBySchema"),
    (lambda d: d["rc2ToRc3Restore"].update(incompatibleMigrations=[237]), "260"),
    (lambda d: d["rc2ToRc3Restore"].update(snapshotRestoreRevertPassed=False), "snapshotRestoreRevertPassed"),
    (lambda d: d["rc2ToRc3Restore"].update(twoStepAppliesFromBaselineForward=False), "twoStepAppliesFromBaselineForward"),
    (lambda d: d.pop("upgradePath"), "upgradePath"),
    (lambda d: d.update(upgradePath="unknown-path"), "upgradePath"),
    (lambda d: d.pop("priorServerDigest"), "candidate or prior identity mismatch"),
    (lambda d: d.update(priorServerDigest="sha256:" + "9" * 64), "candidate or prior identity mismatch"),
    (lambda d: d.update(skipped=True), "did not complete"),
    (lambda d: d.update(status="FAIL"), "did not complete"),
])
def test_booted_restore_proof_fails_closed(tmp_path, mutate, match):
    doc = copy.deepcopy(_valid_v2_proof())
    mutate(doc)
    with pytest.raises(booted.BootedRestoreError, match=match):
        booted.verify_booted_proof(doc, IDENTITY, 900)
    proof_path = tmp_path / "bad.json"
    proof_path.write_text(json.dumps(doc), encoding="utf-8")
    rc = booted.main([
        "--server-sha", SHA,
        "--server-digest", INDEX_DIGEST,
        "--arm64-digest", ARM64_DIGEST,
        "--prior-server-digest", PRIOR_DIGEST,
        "--platform-lock-digest", LOCK_DIGEST,
        "--proof", str(proof_path),
        "--receipts-out", str(tmp_path / "receipts"),
    ])
    assert rc == 1


def test_baseline_expand_contract_upgrade_path_passes_without_rc2_section():
    doc = copy.deepcopy(_valid_v2_proof())
    doc["upgradePath"] = booted.BASELINE_UPGRADE_PATH
    doc.pop("rc2ToRc3Restore")
    booted.verify_booted_proof(doc, IDENTITY, 900)
