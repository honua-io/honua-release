"""Offline checks for the Launch Stack and Runs-Itself dispatch and evidence boundary."""
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

import nightly_receipts

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
REPO = "honua-io/honua-release"
SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
LOCK = "sha256:" + "c" * 64


def workflow(name):
    return yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text())


def test_legacy_native_ecs_stub_workflows_are_retired():
    assert not (WORKFLOWS / "native-ecs-qualification.yml").exists()
    assert not (WORKFLOWS / "gate-native-ecs-qualification.yml").exists()


def test_nightly_orders_cloud_proofs_after_ledger_and_pins_runs():
    jobs = workflow("nightly-certification")["jobs"]
    producer = jobs["cloud_qualification"]
    assert {"protocol_ledger", "launch_stack_qualification"} <= set(producer["needs"])
    assert "protocol_ledger" in jobs["launch_stack_qualification"]["needs"]
    assert producer["outputs"]["launch_stack_run_id"] == (
        "${{ needs.launch_stack_qualification.outputs.launch_stack_run_id }}"
    )
    train = jobs["train"]
    assert "cloud_qualification" in train["needs"]
    assert "needs.cloud_qualification.result == 'success'" in train["if"]
    assert train["with"]["launch_stack_run_id"] == (
        "${{ needs.cloud_qualification.outputs.launch_stack_run_id }}"
    )
    assert train["with"]["runs_itself_run_id"] == (
        "${{ needs.cloud_qualification.outputs.runs_itself_run_id }}"
    )
    train_jobs = workflow("release-train")["jobs"]
    assert train_jobs["gate_cloud_parity"]["uses"] == "./.github/workflows/gate-launch-stack.yml"
    assert train_jobs["gate_runs_itself"]["uses"] == "./.github/workflows/gate-runs-itself.yml"


def test_manual_train_accepts_launch_stack_and_runs_itself_run_ids():
    train = workflow("release-train")
    inputs = train[True]["workflow_dispatch"]["inputs"]
    for name in ("launch_stack_run_id", "runs_itself_run_id"):
        assert inputs[name]["type"] == "string"
        assert inputs[name]["required"] is False


@pytest.mark.parametrize("branch", ["trunk", "another-branch"])
def test_cloud_proof_dispatch_checks_returned_run(branch):
    api = Mock(side_effect=[
        {"workflow_run_id": 42},
        {"id": 42, "event": "workflow_dispatch", "head_branch": branch,
         "path": ".github/workflows/produce-launch-stack-proof.yml"},
    ])
    inputs = {"server_sha": SHA, "server_digest": DIGEST, "platform_lock_digest": LOCK, "candidate_ref": SHA}
    if branch == "trunk":
        assert nightly_receipts.dispatch_cloud_proof(
            api, REPO, nightly_receipts.LAUNCH_STACK_WORKFLOW, inputs
        ) == 42
    else:
        with pytest.raises(LookupError, match="branch"):
            nightly_receipts.dispatch_cloud_proof(
                api, REPO, nightly_receipts.LAUNCH_STACK_WORKFLOW, inputs
            )
    method, path, body = api.call_args_list[0].args
    assert method == "POST"
    assert path.endswith("/produce-launch-stack-proof.yml/dispatches")
    assert body == {
        "ref": "refs/heads/trunk",
        "inputs": inputs,
        "return_run_details": True,
    }
