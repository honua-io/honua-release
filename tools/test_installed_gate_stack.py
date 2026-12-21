"""The AI-native and outcome producers confirm the cohort's gate stack against CloudFormation."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import installed_gate_stack as installed
import rc_gate_window as gate
from test_authenticated_producers import CANDIDATE, STACK, STACK_ID, build_admission

ROOT = Path(__file__).resolve().parents[1]
PRODUCER = ROOT / "tools" / "authenticated_producers.py"
AI_RECEIPTS = ["ai-build.json", "ai-injection.json", "ai-migrate.json", "ai-operate.json", "ai-publish.json"]


def candidate():
    return gate.Candidate(CANDIDATE["serverSha"], CANDIDATE["imageDigest"], CANDIDATE["platformLockDigest"])


def described_stack(**changes):
    stack = {"StackId": STACK_ID, "StackName": STACK, "StackStatus": "DELETE_COMPLETE",
             "Tags": [{"Key": "HonuaGate", "Value": "true"}],
             "Parameters": [{"ParameterKey": "ServerImageUri",
                             "ParameterValue": f"ghcr.io/honua-io/honua-server@{CANDIDATE['imageDigest']}"}]}
    stack.update(changes)
    return {"Stacks": [stack]}


def stack_events(status="CREATE_COMPLETE"):
    return {"StackEvents": [
        {"PhysicalResourceId": STACK_ID, "ResourceType": "AWS::CloudFormation::Stack", "ResourceStatus": "DELETE_COMPLETE"},
        {"PhysicalResourceId": STACK_ID, "ResourceType": "AWS::CloudFormation::Stack", "ResourceStatus": status}]}


@pytest.fixture
def admission(tmp_path):
    root = tmp_path / "admission"
    root.mkdir()
    build_admission(root)
    return root


def answer(monkeypatch, response, events=None):
    asked = []
    responses = {"describe-stacks": response, "describe-stack-events": events or stack_events()}

    def cloudformation(command, stack_id):
        asked.append(stack_id)
        return responses[command]
    monkeypatch.setattr(installed, "cloudformation", cloudformation)
    return asked


def test_a_deleted_gate_stack_that_served_the_candidate_confirms_the_pinned_record(monkeypatch, admission):
    asked = answer(monkeypatch, described_stack())
    record = installed.verify_installed(admission, candidate())
    assert asked == [STACK_ID, STACK_ID]
    assert record["stackName"] == STACK and record["candidate"] == CANDIDATE


@pytest.mark.parametrize("changes", [
    {"StackName": "honua-gate-other"},
    {"StackId": STACK_ID.replace("/0000", "/1111", 1)},
    {"Tags": []},
    {"Parameters": [{"ParameterKey": "ServerImageUri", "ParameterValue": "ghcr.io/x@sha256:" + "d" * 64}]},
    {"StackStatus": "CREATE_COMPLETE"},
])
def test_any_other_stack_is_refused(monkeypatch, admission, changes):
    answer(monkeypatch, described_stack(**changes))
    with pytest.raises(installed.ObservationError):
        installed.verify_installed(admission, candidate())


def test_a_stack_that_was_deleted_without_ever_deploying_is_refused(monkeypatch, admission):
    answer(monkeypatch, described_stack(), stack_events(status="CREATE_FAILED"))
    with pytest.raises(installed.ObservationError, match="never completed its deployment"):
        installed.verify_installed(admission, candidate())


def test_a_harness_record_the_cohort_does_not_pin_is_refused(monkeypatch, admission):
    answer(monkeypatch, described_stack())
    record = admission / "harness.json"
    record.write_text(record.read_text() + " ")
    with pytest.raises(installed.ObservationError, match="not the one the cohort pins"):
        installed.verify_installed(admission, candidate())


def test_a_record_without_a_gate_stack_id_never_asks_cloudformation(monkeypatch, admission):
    asked = answer(monkeypatch, described_stack())
    manifest = json.loads((admission / "cohort.json").read_text())
    record = json.loads((admission / "harness.json").read_text())
    record["stackId"] = "honua-gate-outcome"
    (admission / "harness.json").write_text(json.dumps(record))
    manifest["files"]["harness.json"] = installed.digest(admission / "harness.json")
    (admission / "cohort.json").write_text(json.dumps(manifest))
    with pytest.raises(installed.ObservationError, match="no gate stack id"):
        installed.verify_installed(admission, candidate())
    assert asked == []


def fake_aws(directory, response):
    """An `aws` on PATH that answers describe-stacks and describe-stack-events the way CloudFormation would."""
    directory.mkdir()
    (directory / "describe-stacks.json").write_text(json.dumps(response))
    (directory / "describe-stack-events.json").write_text(json.dumps(stack_events()))
    script = directory / "aws"
    script.write_text(f"#!/bin/sh\ncat '{directory}'/\"$6\".json\n")
    script.chmod(0o755)
    return directory


def run_ai_gate(tmp_path, response):
    admission_root = tmp_path / "admission"
    admission_root.mkdir()
    build_admission(admission_root)
    path = fake_aws(tmp_path / "bin", response)
    env = {**os.environ, "PATH": f"{path}{os.pathsep}{os.environ['PATH']}", "SERVER_SHA": CANDIDATE["serverSha"],
           "SERVER_DIGEST": CANDIDATE["imageDigest"], "LOCK_DIGEST": CANDIDATE["platformLockDigest"],
           "ADMISSION_DIR": "admission"}
    return subprocess.run([sys.executable, str(PRODUCER), "ai"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120, check=False)


def test_the_gate_entry_point_writes_the_ai_receipts_for_a_confirmed_stack(tmp_path):
    result = run_ai_gate(tmp_path, described_stack())
    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in tmp_path.glob("ai-*.json")) == AI_RECEIPTS


def test_the_gate_entry_point_leaves_no_receipt_for_a_stack_that_is_still_running(tmp_path):
    result = run_ai_gate(tmp_path, described_stack(StackStatus="CREATE_COMPLETE"))
    assert result.returncode == 1
    assert "did not finish its cleanup phase" in result.stderr
    assert list(tmp_path.glob("ai-*.json")) == []
