"""Offline fail-closed tests for the AWS ARM64 CFN upgrade and RDS restore drill."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest
import yaml

import cfn_upgrade_dr_aws as aws_drill
from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError
from gate_restored_databases import drill_suffix, restore_names
import reap_gate_stacks as reaper
import run_cfn_upgrade_dr_drill as drill
from test_reap_gate_stacks import CONFIG as REAPER_CONFIG, FakeAws, run as sweep_stacks, stack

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
    proof = drill._assemble_drill_proof(CONFIG, {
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
    proof = drill._assemble_drill_proof(CONFIG, {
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


STACK_NAME = "honua-gate-udr-1"
DATABASE = "honua-gate-udr-1-database-1"
ATTEMPT = "run-1-attempt-1"
CONFIG = drill.DrillConfig(
    identity=IDENTITY, stack_name=STACK_NAME, attempt_id=ATTEMPT, region="us-east-1",
    template_url="https://example.com/deploy.yaml", max_rto_seconds=900, out_dir=Path("out"),
)
DRILL_ARGUMENTS = [
    "--server-sha", SHA, "--server-digest", INDEX_DIGEST, "--arm64-digest", ARM64_DIGEST,
    "--prior-server-digest", PRIOR_DIGEST, "--platform-lock-digest", LOCK_DIGEST, "--stack-name", STACK_NAME,
    "--attempt-id", ATTEMPT, "--template-url", "https://example.com/deploy.yaml",
]


class DrillAws(FakeAws):
    """The drill's stack and its database. The lane role reads both but may not touch other databases."""

    def __init__(self, attempt=ATTEMPT):
        tags = [{"Key": "HonuaGate", "Value": "true"}, {"Key": "HonuaGateAttempt", "Value": attempt},
                {"Key": "honua:restores-database", "Value": "true"}]
        super().__init__([stack(STACK_NAME, tags=tags, params=[
            {"ParameterKey": "Protection", "ParameterValue": "Contain"},
            {"ParameterKey": "DeletionProtection", "ParameterValue": "true"}])])

    def _list_stack_resources(self, _args):
        return {"StackResourceSummaries": [{"LogicalResourceId": "Database", "ResourceType": "AWS::RDS::DBInstance",
                                            "PhysicalResourceId": DATABASE, "ResourceStatus": "CREATE_COMPLETE"}]}


@pytest.fixture
def gate_role(monkeypatch):
    monkeypatch.setenv("HONUA_GATE_CFN_ROLE_ARN", "cfn-role")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    def use(account):
        monkeypatch.setattr(aws_drill, "AwsCliAdapter", lambda _config: account)
        return account
    return use


def test_cleanup_deletes_the_stack_when_the_role_may_not_touch_databases(gate_role, tmp_path):
    account = gate_role(DrillAws())
    assert drill.main(["cleanup", *DRILL_ARGUMENTS, "--out", str(tmp_path)]) == 1
    outcome = json.loads((tmp_path / "teardown.json").read_text(encoding="utf-8"))
    assert outcome["reaped"] == [{"stack": STACK_NAME, "status": "DELETE_COMPLETE"}]
    reasons = [failure["reason"] for failure in outcome["failed"]]
    names = restore_names(DATABASE, STACK_NAME)
    assert [names.instance_id in reasons[0], names.snapshot_id in reasons[1]] == [True, True] and len(reasons) == 2
    assert all("AccessDenied" in reason for reason in reasons)
    assert ("rds", "wait") not in [call[:2] for call in account.calls]
    update = next(call for call in account.calls if call[1] == "update-stack")
    assert "ParameterKey=DeletionProtection,ParameterValue=false" in update
    assert f"Key=HonuaGateAttempt,Value={ATTEMPT}" in update


def test_cleanup_removes_the_restored_database_before_the_stack(gate_role, tmp_path):
    account = gate_role(DrillAws())
    account._as_lane = account._answer
    assert drill.main(["cleanup", *DRILL_ARGUMENTS, "--out", str(tmp_path)]) == 0
    names = restore_names(DATABASE, STACK_NAME)
    operations = account.operations()
    assert operations.index("delete-db-instance") < operations.index("delete-db-snapshot") < operations.index("delete-stack")
    deleted = {call[1]: call[3] for call in account.calls if call[1].startswith("delete-db")}
    assert deleted == {"delete-db-instance": names.instance_id, "delete-db-snapshot": names.snapshot_id}


@pytest.mark.parametrize("sweep", ["the hourly reaper", "a repeated cleanup", "the hourly reaper after the stack"])
def test_the_restored_database_of_a_lost_drill_is_removed_even_after_its_stack(gate_role, sweep):
    account = DrillAws()
    account._as_lane = account._answer
    deleted_stack, = account.stacks.values()
    if sweep == "the hourly reaper":
        report = sweep_stacks(account)
        assert report.reaped == [{"stack": STACK_NAME, "status": "DELETE_COMPLETE"}]
    else:
        deleted_stack |= {"StackStatus": "DELETE_COMPLETE", "DeletionTime": deleted_stack["CreationTime"]}
        report = (reaper.tear_down(account, (STACK_NAME, ATTEMPT), REAPER_CONFIG) if sweep == "a repeated cleanup"
                  else sweep_stacks(account))
        assert "delete-stack" not in account.operations()
    assert {"delete-db-instance", "delete-db-snapshot"} <= set(account.operations()) and report.failed == []


def test_cleanup_leaves_the_stack_of_another_attempt_alone(gate_role, tmp_path):
    account = gate_role(DrillAws(attempt="run-2-attempt-1"))
    with pytest.raises(ObservationError, match="is not a gate stack of attempt"):
        drill.main(["cleanup", *DRILL_ARGUMENTS, "--out", str(tmp_path)])
    assert "delete-stack" not in account.operations()


class RecordingCfn:
    def __init__(self):
        self.created = []

    def create_stack(self, **request):
        self.created.append(request)

    def get_waiter(self, _name):
        return type("Waiter", (), {"wait": lambda _self, **_kwargs: None})()

    def describe_stacks(self, StackName):
        return {"Stacks": [{"Outputs": [{"OutputKey": "DatabaseInstanceIdentifier", "OutputValue": DATABASE},
                                        {"OutputKey": "HonuaUrl", "OutputValue": "https://honua.example.com"}]}]}

    def list_stack_resources(self, StackName):
        return {"StackResourceSummaries": [{"LogicalResourceId": name, "PhysicalResourceId": name.lower()}
                                           for name in ("Cluster", "Service")]}


def test_the_drill_creates_no_stack_for_a_role_that_may_not_read_its_databases(gate_role, monkeypatch):
    cfn = RecordingCfn()
    monkeypatch.setitem(sys.modules, "boto3", type("Boto3", (), {
        "client": staticmethod(lambda _service, region_name: cfn)}))
    gate_role(DrillAws())
    with pytest.raises(RuntimeError, match="no stack was created.*AccessDenied"):
        drill.execute_live_drill(CONFIG)
    assert cfn.created == []


def test_a_database_that_does_not_exist_shows_that_the_role_may_read_databases():
    def account(*_command):
        raise AwsCommandError("aws rds describe-db-instances failed (DBInstanceNotFound)", "DBInstanceNotFound")
    aws_drill.require_database_access(account, STACK_NAME)


def test_the_drill_stack_carries_the_tags_the_reaper_looks_for(gate_role):
    cfn = RecordingCfn()
    aws_drill.create_prior_stack(cfn, CONFIG, "image@sha256:1")
    request, = cfn.created
    assert {tag["Key"]: tag["Value"] for tag in request["Tags"]} == {
        "HonuaGate": "true", "HonuaGateAttempt": ATTEMPT, "honua:restores-database": "true"}


def test_restored_names_keep_their_ending_for_a_long_database_name():
    names = restore_names("honua-gate-" + "a" * 52, STACK_NAME)
    ending = drill_suffix(STACK_NAME)
    assert names.snapshot_id.endswith(f"-snap-{ending}") and names.instance_id.endswith(f"-rst-{ending}")
    assert len(names.snapshot_id) == len(names.instance_id) == 63


class RestoringRds:
    def __init__(self, refused=""):
        self.refused = refused
        self.calls = []

    def __getattr__(self, operation):
        def call(**_request):
            self.calls.append(operation)
            if operation == self.refused:
                raise PermissionError(operation)
            return {"DBInstances": [{"DBInstanceStatus": "available", "Engine": "postgres"}]}
        return call

    def get_waiter(self, _name):
        return type("Waiter", (), {"wait": lambda _self, **_kwargs: None})()


@pytest.mark.parametrize("refused", ["delete_db_instance", "delete_db_snapshot"])
def test_a_restore_that_cannot_be_removed_fails_the_drill(refused):
    restore = {"dbId": DATABASE, "stackName": STACK_NAME}
    with pytest.raises(PermissionError, match=refused):
        aws_drill.run_rds_snapshot_restore(RestoringRds(refused), restore, lambda *_: (3, CHECKSUM))
    complete = RestoringRds()
    assert aws_drill.run_rds_snapshot_restore(complete, restore, lambda *_: (3, CHECKSUM))["postRestoreFeatureCount"] == 3
    assert complete.calls[-2:] == ["delete_db_instance", "delete_db_snapshot"]


def test_the_workflow_gives_the_drill_and_its_cleanup_the_same_attempt():
    text = (ROOT / ".github/workflows/produce-cfn-upgrade-dr-proof.yml").read_text(encoding="utf-8")
    assert text.count('--attempt-id "run-${GITHUB_RUN_ID}-attempt-${GITHUB_RUN_ATTEMPT}"') == 2
