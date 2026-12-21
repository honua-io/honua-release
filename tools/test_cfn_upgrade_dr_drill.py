"""Offline fail-closed tests for the AWS ARM64 CFN upgrade and RDS restore drill."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest
import yaml

import run_cfn_upgrade_dr_drill as drill

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
INDEX_DIGEST = "sha256:" + "1" * 64
ARM64_DIGEST = "sha256:" + "2" * 64
PRIOR_DIGEST = "sha256:" + "3" * 64
LOCK_DIGEST = "sha256:" + "4" * 64
CHECKSUM = "sha256:" + "5" * 64

IDENTITY = drill.DrillIdentity(
    server_sha=SHA,
    server_digest=INDEX_DIGEST,
    arm64_digest=ARM64_DIGEST,
    prior_server_digest=PRIOR_DIGEST,
    platform_lock_digest=LOCK_DIGEST,
)


def _valid_proof() -> dict:
    return {
        "schema": drill.SCHEMA_PROOF,
        "observedAt": "2026-12-01T16:00:00Z",
        "stackName": "honua-gate-udr-123-1",
        "region": "us-east-1",
        "cpuArchitecture": "ARM64",
        "redis": False,
        "serverSha": SHA,
        "imageDigest": INDEX_DIGEST,
        "arm64Digest": ARM64_DIGEST,
        "platformLockDigest": LOCK_DIGEST,
        "rdsRestore": {
            "status": "PASS",
            "rtoSeconds": 412.5,
            "snapshotRestored": True,
            "preSnapshotFeatureCount": 42,
            "postRestoreFeatureCount": 42,
            "preSnapshotChecksum": CHECKSUM,
            "postRestoreChecksum": CHECKSUM,
            "tempInstanceDeleted": True,
            "snapshotDeleted": True,
        },
        "cfnUpgrade": {
            "status": "PASS",
            "changeSetExecuted": True,
            "nMinusOneDigest": PRIOR_DIGEST,
            "candidateDigest": ARM64_DIGEST,
            "upgradedDigestObserved": ARM64_DIGEST,
            "rollbackExecuted": True,
            "rollbackDigestObserved": PRIOR_DIGEST,
            "featuresPreservedAfterUpgrade": True,
            "featuresPreservedAfterRollback": True,
        },
    }


def test_valid_proof_emits_restore_and_upgrade_receipts(tmp_path):
    proof_path = tmp_path / "cfn-upgrade-dr-proof.json"
    proof_path.write_text(json.dumps(_valid_proof()), encoding="utf-8")
    receipts_dir = tmp_path / "receipts"
    rc = drill.main([
        "verify",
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
    upgrade = json.loads((receipts_dir / "operates-8-upgrade.json").read_text(encoding="utf-8"))
    assert restore["row"] == "operates-restore"
    assert restore["assertions"]["architecture"] == "arm64"
    assert restore["assertions"]["rdsRestore"] is True
    assert restore["rtoSeconds"] == 412.5
    assert upgrade["row"] == "operates-8-upgrade"
    assert upgrade["assertions"]["rollingUpgrade"] is True
    assert upgrade["assertions"]["rollbackPassed"] is True
    assert upgrade["assertions"]["launchStack"] is True


@pytest.mark.parametrize(("mutate", "expected"), [
    (lambda d: d.update(cpuArchitecture="X86_64"), "ARM64"),
    (lambda d: d.update(redis=True), "redis=false"),
    (lambda d: d.update(stackName="prod-stack"), "honua-gate-"),
    (lambda d: d["rdsRestore"].update(rtoSeconds=901), "exceeds ceiling"),
    (lambda d: d["rdsRestore"].update(postRestoreFeatureCount=41), "feature counts"),
    (lambda d: d["rdsRestore"].update(postRestoreChecksum="sha256:" + "f" * 64), "checksums"),
    (lambda d: d["rdsRestore"].update(tempInstanceDeleted=False), "restore/cleanup"),
    (lambda d: d["cfnUpgrade"].update(upgradedDigestObserved=PRIOR_DIGEST), "upgraded ECS"),
    (lambda d: d["cfnUpgrade"].update(rollbackDigestObserved=ARM64_DIGEST), "rolled-back ECS"),
    (lambda d: d["cfnUpgrade"].update(featuresPreservedAfterRollback=False), "Change Set"),
])
def test_proof_verification_fails_closed_on_drift(mutate, expected):
    doc = copy.deepcopy(_valid_proof())
    mutate(doc)
    with pytest.raises(ValueError, match=expected):
        drill.verify_proof(doc, IDENTITY, 900)


def test_identity_rejects_same_prior_and_candidate_digest():
    same = drill.DrillIdentity(SHA, INDEX_DIGEST, ARM64_DIGEST, ARM64_DIGEST, LOCK_DIGEST)
    with pytest.raises(ValueError, match="prior_server_digest must differ"):
        drill.validate_identity(same)


def test_workflow_contract_requires_arm64_inputs_and_cleanup():
    wf = yaml.safe_load((ROOT / ".github/workflows/produce-cfn-upgrade-dr-proof.yml").read_text(encoding="utf-8"))
    triggers = wf.get("on") or wf.get(True)
    inputs = triggers["workflow_dispatch"]["inputs"]
    required = {"server_sha", "server_digest", "arm64_digest", "prior_server_digest", "platform_lock_digest"}
    assert required <= set(inputs)
    job = wf["jobs"]["produce"]
    assert job["environment"] == "gate"
    steps = job["steps"]
    cleanup = next(s for s in steps if "teardown" in s.get("name", "").lower())
    assert "always()" in cleanup["if"]


def test_stack_resources_resolves_deploy_yaml_outputs_and_logical_ids():
    import cfn_upgrade_dr_aws as aws_drill

    class FakeCfn:
        def describe_stacks(self, StackName):
            return {"Stacks": [{"Outputs": [
                {"OutputKey": "DatabaseInstanceIdentifier", "OutputValue": "honua-db-1"},
                {"OutputKey": "HonuaUrl", "OutputValue": "https://honua.example.com/"},
            ]}]}

        def list_stack_resources(self, StackName):
            return {"StackResourceSummaries": [
                {"LogicalResourceId": "Cluster", "PhysicalResourceId": "honua-cluster"},
                {"LogicalResourceId": "Service", "PhysicalResourceId": "honua-service"},
            ]}

    resolved = aws_drill.stack_resources(FakeCfn(), "honua-gate-udr-1")
    assert resolved == {
        "dbId": "honua-db-1",
        "cluster": "honua-cluster",
        "service": "honua-service",
        "baseUrl": "https://honua.example.com",
        "adminSecretArn": "",
    }


def test_assemble_drill_proof_fails_closed_when_catalog_drifts():
    cfg = drill.DrillConfig(IDENTITY, "honua-gate-udr-1", "us-east-1", "https://example.com/deploy.yaml", 900, Path("out"))
    proof = drill._assemble_drill_proof(cfg, {
        "rtoSeconds": 120.0,
        "archUp": "ARM64",
        "digestUp": ARM64_DIGEST,
        "digestRb": PRIOR_DIGEST,
        "preCount": 3,
        "preHash": CHECKSUM,
        "postRestoreCount": 3,
        "postRestoreHash": CHECKSUM,
        "upCount": 2,
        "upHash": "sha256:" + "9" * 64,
        "rbCount": 3,
        "rbHash": CHECKSUM,
    })
    assert proof["cfnUpgrade"]["status"] == "FAIL"
    assert proof["cfnUpgrade"]["featuresPreservedAfterUpgrade"] is False
    with pytest.raises(ValueError, match="upgrade/rollback drill did not pass"):
        drill.verify_proof(proof, IDENTITY, 900)


def test_assemble_drill_proof_fails_closed_when_restored_rds_data_drifts():
    cfg = drill.DrillConfig(IDENTITY, "honua-gate-udr-1", "us-east-1", "https://example.com/deploy.yaml", 900, Path("out"))
    proof = drill._assemble_drill_proof(cfg, {
        "rtoSeconds": 120.0,
        "archUp": "ARM64",
        "digestUp": ARM64_DIGEST,
        "digestRb": PRIOR_DIGEST,
        "preCount": 3,
        "preHash": CHECKSUM,
        "postRestoreCount": 2,
        "postRestoreHash": "sha256:" + "8" * 64,
        "upCount": 3,
        "upHash": CHECKSUM,
        "rbCount": 3,
        "rbHash": CHECKSUM,
    })
    assert proof["rdsRestore"]["status"] == "FAIL"
    assert proof["rdsRestore"]["postRestoreFeatureCount"] == 2
    with pytest.raises(ValueError, match="RDS restore drill did not pass"):
        drill.verify_proof(proof, IDENTITY, 900)


def test_canonical_features_digest_rejects_empty_and_detects_property_change():
    import cfn_upgrade_dr_aws as aws_drill

    with pytest.raises(RuntimeError, match="empty"):
        aws_drill._canonical_features_digest([])
    count_a, hash_a = aws_drill._canonical_features_digest(list(aws_drill.SEED_FEATURES))
    modified = copy.deepcopy(list(aws_drill.SEED_FEATURES))
    modified[0]["properties"]["label"] = "Tampered"
    count_b, hash_b = aws_drill._canonical_features_digest(modified)
    assert count_a == count_b == 3
    assert hash_a != hash_b


def test_gate_dr_and_gate_upgrade_consume_cfn_drill_proof():
    dr_text = (ROOT / ".github/workflows/gate-dr.yml").read_text(encoding="utf-8")
    upg_text = (ROOT / ".github/workflows/gate-upgrade.yml").read_text(encoding="utf-8")
    nightly_text = (ROOT / ".github/workflows/nightly-certification.yml").read_text(encoding="utf-8")
    assert "cfn_dr_run_id" in dr_text
    assert "produce-cfn-upgrade-dr-proof.yml" in dr_text
    assert "cfn_upgrade_run_id" in upg_text
    assert "produce-cfn-upgrade-dr-proof.yml" in upg_text
    assert "frozen-lock/platform-lock.json" in nightly_text


class FakeDrillCfn:
    def __init__(self, parameters):
        self.stack = {"StackId": "arn:aws:cloudformation:us-east-1:000000000000:stack/honua-gate-udr-1/9a1b",
                      "StackStatus": "CREATE_COMPLETE", "Parameters": parameters}
        self.calls = []

    def describe_stacks(self, StackName):
        return {"Stacks": [self.stack]}

    def update_stack(self, **kwargs):
        self.calls.append(("update_stack", kwargs["Parameters"]))

    def delete_stack(self, **kwargs):
        self.calls.append(("delete_stack", kwargs["StackName"]))

    def get_waiter(self, name):
        return type("Waiter", (), {"wait": lambda _self, **_kwargs: self.calls.append(("wait", name))})()


class FakeDrillRds:
    def describe_db_instances(self):
        return {"DBInstances": []}

    def describe_db_snapshots(self, SnapshotType):
        return {"DBSnapshots": []}


@pytest.mark.parametrize("parameters, sent", [
    ([{"ParameterKey": "Protection", "ParameterValue": "Contain"},
      {"ParameterKey": "DatabaseDeletionProtection", "ParameterValue": "true"}],
     [{"ParameterKey": "Protection", "ParameterValue": "Watch"},
      {"ParameterKey": "DatabaseDeletionProtection", "ParameterValue": "false"}]),
    ([{"ParameterKey": "Protection", "ParameterValue": "Contain"},
      {"ParameterKey": "DeletionProtection", "ParameterValue": "true"}],
     [{"ParameterKey": "Protection", "UsePreviousValue": True},
      {"ParameterKey": "DeletionProtection", "ParameterValue": "false"}]),
], ids=["old-template", "new-template"])
def test_drill_cleanup_unprotects_for_the_template_then_removes_a_retained_trail(monkeypatch, capsys, parameters,
                                                                                 sent):
    import cfn_upgrade_dr_aws as aws_drill

    cfn = FakeDrillCfn(parameters)
    clients = {"cloudformation": cfn, "rds": FakeDrillRds()}
    monkeypatch.setitem(sys.modules, "boto3", type("Boto3", (), {
        "client": staticmethod(lambda service, region_name: clients[service])}))
    monkeypatch.setenv("HONUA_GATE_CFN_ROLE_ARN", "cfn-role")
    monkeypatch.setattr(aws_drill, "AwsJsonTransport", lambda region: ("transport", region))
    monkeypatch.setattr(aws_drill, "remove_retained_trails", lambda transport, stack_id: (
        cfn.calls.append(("remove_retained_trails", transport, stack_id)) or ([], ["StackKey"])))
    aws_drill.cleanup_resources(type("Config", (), {"stack_name": "honua-gate-udr-1", "region": "us-east-1"})())
    assert cfn.calls == [
        ("update_stack", sent), ("wait", "stack_update_complete"),
        ("delete_stack", "honua-gate-udr-1"), ("wait", "stack_delete_complete"),
        ("remove_retained_trails", ("transport", "us-east-1"), cfn.stack["StackId"]),
    ]
    assert "honua-gate-udr-1 left resources its template retains: StackKey" in capsys.readouterr().out
