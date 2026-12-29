"""The upgrade verifier: the earlier digest comes from the earlier release's manifest, never from the proof."""
from __future__ import annotations

import copy
import json

import pytest
import yaml

import cfn_upgrade_proof as upgrade

CANDIDATE = {"sha": "a" * 40, "digest": "sha256:" + "1" * 64, "platformDigests": {"arm64": "sha256:" + "2" * 64}}
PRIOR = {"sha": "b" * 40, "digest": "sha256:" + "7" * 64, "platformDigests": {"arm64": "sha256:" + "8" * 64}}
LOCK_DIGEST = "sha256:" + "3" * 64
INSTALLERS = {"manifest": "c" * 40, "prior-manifest": "d" * 40}
NEW_TEMPLATE, OLD_TEMPLATE = "sha256:" + "5" * 64, "sha256:" + "6" * 64
NEW, OLD = CANDIDATE["platformDigests"]["arm64"], PRIOR["platformDigests"]["arm64"]
PROOF = {
    "schema": upgrade.SCHEMA_UPGRADE_PROOF, "status": "PASS", "observedAt": "2027-01-05T00:00:00Z",
    "stackName": "honua-gate-42-src", "cpuArchitecture": "ARM64", "redis": False, "serverSha": CANDIDATE["sha"],
    "imageDigest": CANDIDATE["digest"], "arm64Digest": NEW, "platformLockDigest": LOCK_DIGEST,
    "cleanup": {"alwaysRan": True, "left": []},
    "cfnUpgrade": {
        "nMinusOneInstallerSha": INSTALLERS["prior-manifest"], "candidateInstallerSha": INSTALLERS["manifest"],
        "nMinusOneTemplateSha256": OLD_TEMPLATE, "upgradedTemplateSha256Observed": NEW_TEMPLATE,
        "rollbackTemplateSha256Observed": OLD_TEMPLATE,
        "nMinusOneDigest": OLD, "candidateDigest": NEW, "upgradedDigestObserved": NEW, "rollbackDigestObserved": OLD,
        "changeSetExecuted": True, "rollbackExecuted": True, "featuresPreservedAfterUpgrade": True,
        "featuresPreservedAfterRollback": True, "readsDuringUpgrade": {"total": 60, "failed": 0},
        "readsDuringRollback": {"total": 60, "failed": 0}}}


@pytest.fixture
def verify(tmp_path):
    def run(proof, prior=PRIOR):
        paths = {}
        for name, server in (("manifest", CANDIDATE), ("prior-manifest", prior)):
            paths[name] = tmp_path / f"{name}.yaml"
            paths[name].write_text(yaml.safe_dump({"components": {"honua-server": server}, "installer": {"sha": INSTALLERS[name]}}))
        (tmp_path / "proof.json").write_text(json.dumps(proof))
        return upgrade.main([
            "--manifest", str(paths["manifest"]), "--prior-manifest", str(paths["prior-manifest"]),
            "--platform-lock-digest", LOCK_DIGEST, "--proof", str(tmp_path / "proof.json"),
            "--receipts-out", str(tmp_path / "receipts")])
    run.receipts = tmp_path / "receipts"
    return run


def test_a_complete_proof_emits_the_upgrade_receipt(verify, tmp_path):
    assert verify(PROOF) == 0
    receipt = json.loads((tmp_path / "receipts" / "operates-8-upgrade.json").read_text())
    assert receipt["status"] == "PASS" and receipt["assertions"]["nMinusOneReaderCompatible"] is True


@pytest.mark.parametrize("gap", [
    ("upgradedTemplateSha256Observed", OLD_TEMPLATE), ("rollbackTemplateSha256Observed", NEW_TEMPLATE),
    ("nMinusOneInstallerSha", INSTALLERS["manifest"]), ("candidateInstallerSha", INSTALLERS["prior-manifest"]),
    ("candidateInstallerSha", None),
    ("nMinusOneDigest", NEW), ("upgradedDigestObserved", OLD), ("rollbackDigestObserved", NEW),
    ("changeSetExecuted", False), ("rollbackExecuted", False), ("featuresPreservedAfterUpgrade", False),
    ("featuresPreservedAfterRollback", None), ("readsDuringUpgrade", {"total": 60, "failed": 1}),
    ("readsDuringRollback", {"total": 19, "failed": 0}), ("readsDuringRollback", None)])
def test_a_proof_with_a_gap_emits_no_receipt(verify, capsys, gap):
    name, value = gap
    proof = copy.deepcopy(PROOF)
    proof["cfnUpgrade"][name] = value
    assert verify(proof) == 1
    assert name in capsys.readouterr().err and not verify.receipts.exists()


@pytest.mark.parametrize("prior", [CANDIDATE, {**PRIOR, "platformDigests": {}}])
def test_an_earlier_release_that_is_the_candidate_or_has_no_digest_emits_no_receipt(verify, tmp_path, prior):
    assert verify(PROOF, prior) == 1 and not (tmp_path / "receipts").exists()
