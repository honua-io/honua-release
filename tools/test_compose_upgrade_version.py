"""Admission must reject wrong-version bytes even when the upgrade itself succeeds."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

import compose_upgrade_prior as cu
from compose_upgrade_version import version_evidence
from test_compose_upgrade_maps import proof as map_proof
from test_compose_upgrade_ga_baseline import resolve_ga
from test_compose_upgrade_prior import harness_identity, rc


def evidence(label="2026.1.0"):
    pair = resolve_ga([rc("2026.1-rc.2", "2026-11-20T00:00:00Z", "2"),
                       rc("2026.1-rc.3", "2026-12-01T00:00:00Z", "3")], label)
    identity = harness_identity(pair["candidate"], pair["candidate"].rsplit("@", 1)[1])
    identity["runtimeIdentity"]["observedVersion"] = "2026.1.0"
    identity["imageVersion"] = "2026.1.0"
    return pair, {"candidate": identity, "restart": deepcopy(identity)}


def forward_observed():
    from compose_upgrade_forward import RESTART_CHECKS
    return {"migrationPolicy": "forward-only", "customerSteps": {"preUpgradeBackup": True},
            "candidateRestart": dict.fromkeys(RESTART_CHECKS, True)}


def preserved_observed():
    from test_compose_upgrade_credentials import proof as credential_proof
    from test_compose_upgrade_forward import vocabulary_proof
    from test_compose_upgrade_services import proof as service_proof
    return {**forward_observed(), "services": service_proof(), "maps": map_proof(),
            "vocabulary": vocabulary_proof(), "credentials": credential_proof()}


def receipt(pair, phases, **overrides):
    inputs = dict(scenario="normal", status="pass", why="upgrade succeeded", observed=preserved_observed(),
                  phases=phases, harness={}, run="run", commit="commit")
    inputs.update(overrides)
    return cu.build_receipt(pair, **inputs)


def test_ga_requires_normalized_version_from_the_selected_manifest():
    pair, phases = evidence()
    assert pair["candidate_version"] == "2026.1.0"
    result = receipt(pair, phases)
    assert result["status"] == "pass"
    assert result["versionEvidence"] == {
        "status": "pass", "expectedVersion": "2026.1.0", "runtimeVersion": "2026.1.0",
        "imageVersion": "2026.1.0", "why": "installed runtime and OCI versions match the candidate"}


def test_runtime_build_suffix_must_name_the_candidate_revision():
    """The shipped image reports `<version>+<sha7>`; only the candidate's own revision is accepted."""
    pair, phases = evidence()
    phases["candidate"]["runtimeIdentity"]["observedVersion"] = "2026.1.0+ccccccc"
    result = receipt(pair, phases)
    assert result["status"] == "pass"
    assert result["versionEvidence"]["runtimeVersion"] == "2026.1.0+ccccccc"


@pytest.mark.parametrize("value", ["2026.1.0+ddddddd", "2026.1.0+cccccc", "2026.1.0+cccccccc",
                                   "2026.1.0+", "2026.1.0+ccccccc+ccccccc", "2026.1.0-rc.2+ccccccc"])
def test_foreign_or_malformed_runtime_build_suffix_fails_admission(value):
    pair, phases = evidence()
    phases["candidate"]["runtimeIdentity"]["observedVersion"] = value
    result = receipt(pair, phases)
    assert result["status"] == "fail"
    assert result["versionEvidence"]["status"] == "fail"


@pytest.mark.parametrize("value", [None, "", "2026.1.0-rc.2", "2026.1.1", "2026.1", " 2026.1.0", 2026])
@pytest.mark.parametrize("surface", ["runtime", "oci"])
def test_missing_stale_or_inexact_versions_fail_admission(surface, value):
    pair, phases = evidence()
    if surface == "runtime":
        phases["candidate"]["runtimeIdentity"]["observedVersion"] = value
    else:
        phases["candidate"]["imageVersion"] = value
    result = receipt(pair, phases)
    assert result["status"] == "fail"
    assert result["why"].startswith("candidate version refused:")
    assert "upgrade succeeded" in result["why"]
    assert result["versionEvidence"]["status"] == "fail"


@pytest.mark.parametrize("field,value", [
    ("imageID", ""), ("imageID", "other-image"), ("expectedImageID", None),
    ("platform", "linux/arm64"), ("runtimeIdentity", None),
])
def test_a_matching_version_from_the_wrong_container_does_not_certify(field, value):
    pair, phases = evidence()
    phases["candidate"][field] = value
    assert receipt(pair, phases)["status"] == "fail"


@pytest.mark.parametrize("field", ["imageReference", "imageDigest"])
def test_another_image_cannot_lend_its_version_to_the_candidate(field):
    pair, phases = evidence()
    phases["candidate"]["runtimeIdentity"][field] = "sha256:" + "f" * 64
    assert receipt(pair, phases)["status"] == "fail"


@pytest.mark.parametrize("reference", [None, "server:latest", "server@sha256:bad"])
def test_candidate_reference_requires_a_complete_immutable_digest(reference):
    pair, phases = evidence()
    pair["candidate"] = reference
    assert receipt(pair, phases)["status"] == "fail"


@pytest.mark.parametrize("phase", [None, [], "invalid"])
def test_malformed_or_absent_candidate_identity_fails_closed(phase):
    pair, _ = evidence()
    assert receipt(pair, {"candidate": phase})["status"] == "fail"


def test_install_and_rollback_observations_cannot_replace_candidate_evidence():
    pair, phases = evidence()
    assert receipt(pair, {"install": phases["candidate"], "rollback": phases["candidate"]})["status"] == "fail"


@pytest.mark.parametrize("expected", ["garbage", "2026.1", "honua-2026.1.0", [], 2026])
def test_malformed_expected_version_is_a_failure_rather_than_an_exception(expected):
    pair, phases = evidence()
    pair["candidate_version"] = expected
    assert receipt(pair, phases)["status"] == "fail"


@pytest.mark.parametrize("status", ["fail", "blocked"])
def test_version_match_cannot_promote_a_failed_or_blocked_upgrade(status):
    pair, phases = evidence()
    assert receipt(pair, phases, status=status)["status"] == status


def test_negative_control_is_still_judged_by_the_original_harness_assertion():
    pair, _ = evidence()
    result = receipt(pair, {}, scenario="negative-control", why="injected seed loss caught")
    assert result["status"] == "pass"
    assert result["why"] == "injected seed loss caught"
    assert result["versionEvidence"]["status"] == "fail"


def test_an_unversioned_pair_fails_admission():
    pair, phases = evidence()
    del pair["candidate_version"]
    assert version_evidence(pair, phases)["status"] == "fail"
    assert receipt(pair, phases)["status"] == "fail"


def test_cli_writes_failed_receipt_for_successful_harness_with_stale_oci_version(tmp_path):
    pair, phases = evidence()
    phases["candidate"]["imageVersion"] = "2026.1.0-rc.2"
    pair_path = tmp_path / "pair.json"
    pair_path.write_text(json.dumps(pair))
    (tmp_path / "compose-candidate-identity.json").write_text(json.dumps(phases["candidate"]))
    output = tmp_path / "receipt.json"
    assert cu.main(["receipt", "--pair", str(pair_path), "--scenario", "normal", "--status", "pass",
                    "--phase-dir", str(tmp_path), "--output", str(output)]) == 0
    result = json.loads(output.read_text())
    assert result["status"] == "fail"
    assert result["versionEvidence"]["imageVersion"] == "2026.1.0-rc.2"


@pytest.mark.parametrize("content,expected,why", [
    ('{"status": "fail", "why": "candidate version refused"}', "fail", "candidate version refused"),
    ('{"status": "pass", "why": "proven"}', "pass", "proven"),
    ('{"status": "blocked", "why": "no baseline"}', "blocked", "no baseline"),
    ('{"status": "skipped", "why": "not run"}', "fail", "not run"),
    ("truncated", "fail", "compose receipt is missing or unreadable"),
    (None, "fail", "compose receipt is missing or unreadable"),
])
def test_workflow_takes_the_required_fragment_from_the_receipt(tmp_path, content, expected, why):
    """Run the receipt step's propagation block with no qualification lock supplied."""
    workflow = yaml.safe_load(Path(".github/workflows/gate-upgrade.yml").read_text())
    steps = workflow["jobs"]["compose-upgrade"]["steps"]
    run = next(step["run"] for step in steps if "compose_upgrade_prior.py receipt" in step.get("run", ""))
    # Exercise the actual status propagation block against a temporary receipt; no Docker or dispatch.
    start = run.index("# Only the receipt sets")
    script = run[start:run.index("cat /tmp/cu/compose-upgrade-receipt.json")]
    receipt_path = tmp_path / "receipt.json"
    if content is not None:
        receipt_path.write_text(content)
    script = script.replace("/tmp/cu/compose-upgrade-receipt.json", str(receipt_path))
    envfile = tmp_path / "env"
    env = {"GITHUB_ENV": str(envfile), "PATH": os.environ.get("PATH", os.defpath)}
    subprocess.run(["bash", "-uo", "pipefail", "-c", script], env=env, check=True)
    assert [line.strip() for line in envfile.read_text().splitlines()] == [
        f"compose_status={expected}", f"compose_why={why}"]


def test_a_harness_pass_reaches_the_required_fragment_only_through_the_receipt():
    steps = yaml.safe_load(Path(".github/workflows/gate-upgrade.yml").read_text())["jobs"]["compose-upgrade"]["steps"]
    writers = [step["name"] for step in steps if "compose_status=" in step.get("run", "")]
    assert writers == ["Assemble the compose upgrade receipt"]


def test_a_receipt_written_by_a_crashed_assembly_is_discarded(tmp_path):
    workflow = yaml.safe_load(Path(".github/workflows/gate-upgrade.yml").read_text())
    run = next(step["run"] for step in workflow["jobs"]["compose-upgrade"]["steps"]
               if "compose_upgrade_prior.py receipt" in step.get("run", ""))
    receipt_path = tmp_path / "compose-upgrade-receipt.json"
    script = run[run.index("if ! python"):].replace("${{ matrix.scenario }}", "normal").replace("/tmp/cu", str(tmp_path))
    crash = f"""python() {{ echo '{{"status": "pass", "why": "proven"}}' > {receipt_path}; return 1; }}\nbind=()\n"""
    envfile = tmp_path / "env"
    subprocess.run(["bash", "-uo", "pipefail", "-c", crash + script], check=True, env={
        "PATH": os.environ["PATH"], "GITHUB_ENV": str(envfile), "GITHUB_SERVER_URL": "", "GITHUB_REPOSITORY": "",
        "GITHUB_RUN_ID": "", "GITHUB_SHA": ""})
    assert "compose_status=fail" in envfile.read_text() and "compose_status=pass" not in envfile.read_text()
