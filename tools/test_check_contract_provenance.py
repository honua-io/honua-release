"""Offline fail-closed tests for vendored contract provenance and fake CLI shapes."""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
from pathlib import Path
import shutil

import pytest

import check_contract_provenance as provenance
import cli_response_shapes as shapes

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "contracts" / "vendored-provenance.json"


def _copy_baselines(tmp_path: Path) -> tuple[Path, dict]:
    dest = tmp_path / "contracts" / "baselines" / "2026.1"
    shutil.copytree(ROOT / "contracts" / "baselines" / "2026.1", dest)
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return tmp_path, manifest


def test_committed_provenance_manifest_verifies_repo_baselines():
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    verified = provenance.verify_provenance(ROOT, manifest)
    assert len(verified) == 8
    assert provenance.main(["verify", "--root", str(ROOT), "--manifest", str(MANIFEST_PATH)]) == 0


def test_one_byte_mutation_fails_provenance_check(tmp_path):
    root, manifest = _copy_baselines(tmp_path)
    target = root / manifest["contracts"][0]["localPath"]
    raw = bytearray(target.read_bytes())
    raw[-1] = ord(" ") if raw[-1] != ord(" ") else ord("\n")
    target.write_bytes(bytes(raw))
    manifest_path = root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert provenance.main(["verify", "--root", str(root), "--manifest", str(manifest_path)]) == 1
    with pytest.raises(provenance.ProvenanceError, match="mismatch"):
        provenance.verify_provenance(root, manifest)


def test_missing_provenance_entry_for_new_contract_fails_closed(tmp_path):
    root, manifest = _copy_baselines(tmp_path)
    extra = root / "contracts" / "baselines" / "2026.1" / "honua-server" / "untracked-api.json"
    extra.write_text("{}", encoding="utf-8")
    with pytest.raises(provenance.ProvenanceError, match="missing provenance entry"):
        provenance.verify_provenance(root, manifest)


def test_invalid_manifest_entries_fail_closed(tmp_path):
    root, manifest = _copy_baselines(tmp_path)
    bad_sha = copy.deepcopy(manifest)
    bad_sha["contracts"][0]["sha256"] = "sha256:not-hex"
    with pytest.raises(provenance.ProvenanceError, match="expected sha256"):
        provenance.verify_provenance(root, bad_sha)

    empty = copy.deepcopy(manifest)
    empty["contracts"] = []
    with pytest.raises(provenance.ProvenanceError, match="nonempty list"):
        provenance.verify_provenance(root, empty)

    missing_ref = copy.deepcopy(manifest)
    missing_ref["contracts"][0]["producerRef"] = ""
    with pytest.raises(provenance.ProvenanceError, match="producerRef"):
        provenance.verify_provenance(root, missing_ref)


def test_staleness_check_flags_expired_entries_and_passes_fresh_clock(tmp_path):
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    report_path = tmp_path / "staleness.json"
    rc_stale = provenance.main([
        "staleness",
        "--root", str(ROOT),
        "--manifest", str(MANIFEST_PATH),
        "--now", "2026-12-22T00:00:00Z",
        "--report-out", str(report_path),
    ])
    assert rc_stale == 1
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "FAIL"
    stale_paths = {item["localPath"] for item in report["staleContracts"]}
    assert "contracts/baselines/2026.1/honua-sdk-dotnet/public-api.json" in stale_paths

    rc_fresh = provenance.main([
        "staleness",
        "--root", str(ROOT),
        "--manifest", str(MANIFEST_PATH),
        "--now", "2026-12-18T23:59:00Z",
    ])
    assert rc_fresh == 1
    verified = provenance.verify_provenance(ROOT, manifest)
    fresh_now = dt.datetime(2026, 12, 18, 23, 59, tzinfo=dt.timezone.utc)
    for rec in verified:
        rec["pinnedAt"] = fresh_now
    assert provenance.evaluate_staleness(verified, fresh_now) == []


@pytest.mark.parametrize(("shape_name", "payload", "remove_field"), [
    ("gh.run_list_item", {"databaseId": 7, "status": "completed"}, "status"),
    ("aws.ecs_describe_services", {"services": [{"taskDefinition": "td:1", "desiredCount": 1}]}, "desiredCount"),
    (
        "aws.ecs_describe_task_definition",
        {"taskDefinition": {"runtimePlatform": {"cpuArchitecture": "ARM64"}, "containerDefinitions": [{"image": "img@sha256:" + "a" * 64}]}},
        "image",
    ),
    (
        "aws.rds_describe_db_instances",
        {"DBInstances": [{"DBInstanceIdentifier": "db-1", "DBInstanceStatus": "available", "Engine": "postgres"}]},
        "Engine",
    ),
    (
        "aws.cfn_describe_stacks",
        {"Stacks": [{"StackName": "honua-gate-1", "StackStatus": "CREATE_COMPLETE", "Parameters": []}]},
        "StackStatus",
    ),
    (
        "aws.sqs_receive_message",
        {"Messages": [{"Body": "{}", "ReceiptHandle": "rh-1"}]},
        "ReceiptHandle",
    ),
])
def test_fake_cli_shape_contracts_accept_valid_and_reject_missing_field(shape_name, payload, remove_field):
    shapes.validate_shape(shape_name, payload)
    broken = copy.deepcopy(payload)
    _delete_key(broken, remove_field)
    with pytest.raises(shapes.ShapeContractError):
        shapes.validate_shape(shape_name, broken)


def _delete_key(obj, target: str) -> bool:
    if isinstance(obj, dict):
        if target in obj:
            del obj[target]
            return True
        return any(_delete_key(v, target) for v in obj.values())
    if isinstance(obj, list):
        return any(_delete_key(item, target) for item in obj)
    return False


def test_unknown_cli_shape_fails_closed():
    with pytest.raises(shapes.ShapeContractError, match="unknown CLI response shape"):
        shapes.validate_shape("aws.unknown_op", {})


@pytest.mark.parametrize("bad_path", ["../outside.json", "/etc/passwd"])
def test_path_traversal_and_absolute_paths_fail_closed(tmp_path, bad_path):
    root, manifest = _copy_baselines(tmp_path)
    bad = copy.deepcopy(manifest)
    bad["contracts"][0]["localPath"] = bad_path
    with pytest.raises(provenance.ProvenanceError, match="relative within repo root"):
        provenance.verify_provenance(root, bad)

    bad_root = copy.deepcopy(manifest)
    bad_root["contractRoots"] = [bad_path]
    with pytest.raises(provenance.ProvenanceError, match="relative within repo root"):
        provenance.verify_provenance(root, bad_root)
