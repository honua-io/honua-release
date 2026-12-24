"""The restore verifier: a complete proof earns both receipts, and every gap earns none."""
from __future__ import annotations

import copy
import json

import pytest
import yaml

import booted_restore_proof as booted
from cfn_drill_proof import ProofError

SERVER = {"sha": "a" * 40, "digest": "sha256:" + "1" * 64, "platformDigests": {"arm64": "sha256:" + "2" * 64}}
LOCK_DIGEST = "sha256:" + "3" * 64
FEATURES, FILES = "sha256:" + "5" * 64, "sha256:" + "6" * 64
PROOF = {
    "schema": booted.SCHEMA_BOOTED_PROOF, "status": "PASS", "observedAt": "2027-01-05T00:00:00Z",
    "stackName": "honua-gate-42-src", "cpuArchitecture": "ARM64", "redis": False,
    "serverSha": SERVER["sha"], "imageDigest": SERVER["digest"], "arm64Digest": SERVER["platformDigests"]["arm64"],
    "platformLockDigest": LOCK_DIGEST, "cleanup": {"alwaysRan": True, "left": []},
    "rdsRestore": {
        "status": "PASS", "rtoSeconds": 600.0, "serviceRecoverySeconds": 2400.0, "restoredInstanceId": "restored-db",
        "snapshotRestored": True, "preSnapshotFeatureCount": 3, "postRestoreFeatureCount": 3,
        "preSnapshotChecksum": FEATURES, "postRestoreChecksum": FEATURES, "tempInstanceDeleted": True,
        "snapshotDeleted": True},
    "serverBoot": {
        "status": "PASS", "bootedAgainstRestoredInstanceId": "restored-db",
        "runningDigestObserved": SERVER["platformDigests"]["arm64"], "readinessHttpStatus": 200,
        "restoredDbConnected": True, "restoredObjectStorageConnected": True, "readSmokePassed": True,
        "writeSmokePassed": True, "priorCredentialsInvalidated": True, "priorSessionsInvalidated": True,
        "objectStorageChecksumBefore": FILES, "objectStorageChecksumAfter": FILES}}


@pytest.fixture
def verify(tmp_path):
    def run(proof):
        manifest, proof_path = tmp_path / "manifest.yaml", tmp_path / "proof.json"
        manifest.write_text(yaml.safe_dump({"components": {"honua-server": SERVER}}))
        proof_path.write_text(json.dumps(proof))
        return booted.main(["--manifest", str(manifest), "--platform-lock-digest", LOCK_DIGEST,
                            "--proof", str(proof_path), "--receipts-out", str(tmp_path / "receipts")])
    run.receipts = tmp_path / "receipts"
    return run


def test_a_complete_proof_emits_the_restore_and_the_recovery_receipt(verify, tmp_path):
    assert verify(PROOF) == 0
    receipts = tmp_path / "receipts"
    restore = json.loads((receipts / "operates-restore.json").read_text())
    recovery = json.loads((receipts / "recovery-operates-restore.json").read_text())
    assert restore["status"] == "PASS" and restore["rtoSeconds"] == 600.0 and restore["assertions"]["serverBootVerified"]
    assert (recovery["value"], recovery["unit"]) == (40.0, "minutes")
    assert "40.0 minutes" in (receipts / "release-notes.md").read_text()


@pytest.mark.parametrize("gap", [
    (("schema",), "honua.cfn-upgrade-dr-proof/v1"), (("status",), "FAIL"), (("cpuArchitecture",), "X86_64"),
    (("redis",), True), (("stackName",), "production"), (("serverSha",), "b" * 40),
    (("platformLockDigest",), "sha256:" + "9" * 64), (("cleanup", "alwaysRan"), False),
    (("cleanup", "left"), ["Database remains"]), (("rdsRestore", "rtoSeconds"), 901),
    (("rdsRestore", "rtoSeconds"), True), (("rdsRestore", "serviceRecoverySeconds"), 599),
    (("rdsRestore", "postRestoreFeatureCount"), 2), (("rdsRestore", "postRestoreChecksum"), FILES),
    (("rdsRestore", "snapshotRestored"), False), (("rdsRestore", "tempInstanceDeleted"), False),
    (("rdsRestore", "snapshotDeleted"), False), (("serverBoot",), None),
    (("serverBoot", "bootedAgainstRestoredInstanceId"), "source-db"),
    (("serverBoot", "runningDigestObserved"), SERVER["digest"]), (("serverBoot", "readinessHttpStatus"), 503),
    (("serverBoot", "objectStorageChecksumAfter"), FEATURES),
    *((("serverBoot", check), False) for check in booted.BOOT_CHECKS)])
def test_a_proof_with_a_gap_emits_no_receipt(verify, capsys, gap):
    place, value = gap
    proof = copy.deepcopy(PROOF)
    *parents, last = place
    target = proof
    for name in parents:
        target = target[name]
    target[last] = value
    assert verify(proof) == 1
    assert "drill proof rejected: ProofError" in capsys.readouterr().err and not verify.receipts.exists()


def test_only_proof_errors_come_from_a_malformed_proof():
    with pytest.raises(ProofError):
        booted.verify_booted_proof([], None)
