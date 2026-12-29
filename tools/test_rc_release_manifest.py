"""RC assets must identify the admitted image, not the working manifest's label."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rc_release_manifest as release

SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
LOCK = "sha256:" + "c" * 64
IMAGE = "ghcr.io/honua-io/honua-server:nightly-aaaaaaa"


def inputs():
    return release.ReleaseInputs("2026.1-rc.1", IMAGE, LOCK)


def manifest():
    return {"platformRelease": "2026.1-rc.2", "status": "draft",
            "candidate": {"ref": SHA, "refSource": "trunk"},
            "components": {"honua-server": {"sha": SHA, "image": "old-tag", "digest": DIGEST},
                           "sdk": {"version": "1.2.3"}}, "dbSchema": {"min": 135},
            "platformLockEvidence": {"contentDigests": {"okf": {"sha256": "1"}}, "fixtures": ["a"]}}


def report():
    return {"admissible": True, "candidate": {
        "server_sha": SHA, "server_digest": DIGEST, "platform_lock": LOCK}}


def test_snapshot_names_the_rc_and_preserves_candidate_metadata():
    original = manifest()
    before = copy.deepcopy(original)
    result = release.snapshot(original, report(), inputs())
    assert original == before
    assert result["platformRelease"] == "2026.1-rc.1"
    assert result["status"] == "rc"
    assert result["components"]["honua-server"] == {"sha": SHA, "image": IMAGE, "digest": DIGEST}
    assert result["components"]["sdk"] == original["components"]["sdk"]
    assert result["dbSchema"] == original["dbSchema"]
    assert result["releaseAdmission"] == report()["candidate"]
    # The existing server N-1 reader consumes this indented YAML block.
    text = yaml.safe_dump(result, sort_keys=False)
    assert f"  honua-server:\n    sha: {SHA}\n    image: {IMAGE}\n    digest: {DIGEST}\n" in text


@pytest.mark.parametrize("field,value", [
    ("server_sha", "d" * 40), ("server_sha", "short"),
    ("server_digest", "sha256:" + "d" * 64), ("server_digest", "latest"),
    ("platform_lock", "sha256:" + "d" * 64), ("platform_lock", None),
])
def test_refuses_mismatched_or_malformed_gate_candidate(field, value):
    evidence = report()
    evidence["candidate"][field] = value
    with pytest.raises(ValueError):
        release.snapshot(manifest(), evidence, inputs())


@pytest.mark.parametrize("admitted", [False, None, "true", 1])
def test_refuses_missing_or_nonboolean_admission(admitted):
    evidence = report()
    evidence["admissible"] = admitted
    with pytest.raises(ValueError, match="admitted"):
        release.snapshot(manifest(), evidence, inputs())


def test_refuses_a_different_dispatch_candidate():
    source = manifest()
    source["candidate"]["ref"] = "d" * 40
    with pytest.raises(ValueError, match="candidate"):
        release.snapshot(source, report(), inputs())


@pytest.mark.parametrize("label", ["2026.1", "2026.1-rc.0", "../bad", "2026.1-rc.1\n"])
def test_refuses_non_rc_release_labels(label):
    with pytest.raises(ValueError, match="label"):
        release.snapshot(manifest(), report(), release.ReleaseInputs(label, IMAGE, LOCK))


@pytest.fixture
def cli(tmp_path):
    """Runs the tool on an admitted manifest, the tagged commit's manifest and a gate report."""
    def run(tagged, gate):
        paths = {name: tmp_path / name for name in ("admitted", "tagged", "gate-window", "out")}
        for name, content in (("admitted", manifest()), ("tagged", tagged), ("gate-window", gate)):
            paths[name].write_text(json.dumps(content))
        result = subprocess.run([sys.executable, str(Path(release.__file__)), "--manifest", str(paths["admitted"]),
                                 "--tagged-manifest", str(paths["tagged"]), "--gate-window", str(paths["gate-window"]),
                                 "--label", inputs().label, "--image", IMAGE, "--platform-lock", LOCK,
                                 "--out", str(paths["out"])], capture_output=True, text=True)
        return result, paths["out"]
    return run


def test_cli_refuses_a_red_window_without_creating_a_manifest(cli):
    result, out = cli(manifest(), {**report(), "admissible": False})
    assert result.returncode != 0
    assert "admitted" in result.stderr
    assert not out.exists()


def test_cli_publishes_the_admitted_manifest_when_the_tagged_commit_pins_the_same(cli):
    result, out = cli({**manifest(), "snapshotDate": "later"}, report())
    assert result.returncode == 0, result.stderr
    assert "snapshotDate" not in yaml.safe_load(out.read_text())


def test_cli_accepts_evidence_that_is_only_recorded_after_the_gates(cli):
    evidence = {**manifest()["platformLockEvidence"], "sbom": ["s"], "provenance": ["p"], "notes": "n"}
    result, _ = cli({**manifest(), "platformLockEvidence": evidence}, report())
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("section,pins", [
    ("platformLockEvidence", {**manifest()["platformLockEvidence"], "contentDigests": {"okf": {"sha256": "2"}}}),
    ("platformLockEvidence", {**manifest()["platformLockEvidence"], "fixtures": ["b"]}),
    ("installer", {"sha": "e" * 40}), ("clientArtifacts", {"sdk-js": {"version": "2"}}),
    ("components", {**manifest()["components"], "sdk": {"version": "1.2.4"}}),
    ("disasterRecovery", {"sha": "e" * 40}), ("experimental", {"honua-mobile": {"sha": "e" * 40}}),
])
def test_cli_refuses_a_tagged_commit_that_pins_something_no_gate_examined(cli, section, pins):
    result, out = cli({**manifest(), section: pins}, report())
    assert result.returncode != 0 and not out.exists()
    assert f"pins another {section}" in result.stderr


def test_workflow_publishes_the_snapshot_and_renders_its_notes():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/rc-release.yml"
    workflow = yaml.safe_load(path.read_text())
    steps = workflow["jobs"]["gate-window"]["steps"]
    snapshot_step = next(step for step in steps if "tools/rc_release_manifest.py" in step.get("run", ""))
    assert "if" not in snapshot_step  # Successful gate evaluation is required.
    assert "--gate-window gate-window.json" in snapshot_step["run"]
    assert "--platform-lock" in snapshot_step["run"]
    assert "--out finalized-manifest.yaml" in snapshot_step["run"]
    assert "--manifest candidate-lock/platform-manifest.yaml" in snapshot_step["run"]
    assert "--tagged-manifest platform-manifest.yaml" in snapshot_step["run"]
    notes = next(step["run"] for step in steps if step.get("name") == "Render the rc notes")
    assert "--manifest finalized-manifest.yaml" in notes
    assert "--server-image" not in notes and "--server-digest" not in notes
    upload = next(step["with"]["path"] for step in steps if "upload-artifact@" in step.get("uses", ""))
    assert {"finalized-manifest.yaml", "candidate-lock/platform-manifest.yaml"} <= set(upload.splitlines())
    assert "platform-manifest.yaml" not in upload.splitlines()
    publish = workflow["jobs"]["publish"]["steps"][-1]["run"]
    assert "out/finalized-manifest.yaml" in publish and "out/candidate-lock/platform-manifest.yaml" in publish


def test_workflow_dry_run_falls_back_when_finalized_manifest_is_absent():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/rc-release.yml"
    workflow = yaml.safe_load(path.read_text())
    steps = workflow["jobs"]["gate-window"]["steps"]
    notes = next(step["run"] for step in steps if step.get("name") == "Render the rc notes")
    assert "[ -f finalized-manifest.yaml ]" in notes
    assert "--manifest platform-manifest.yaml" in notes
    upload = next(step["with"] for step in steps if "upload-artifact@" in step.get("uses", ""))
    assert upload["if-no-files-found"] == "warn"


def test_snapshot_refuses_component_stamps_for_another_rc():
    source = manifest()
    source["components"]["honua-server"].update({
        "artifactVersion": "2026.1.0-rc.2", "releaseVersion": "2026.1.0-rc.2",
        "artifactSourceRevision": SHA, "platformDigests": {"linux/amd64": DIGEST}})
    with pytest.raises(ValueError, match="platform version"):
        release.snapshot(source, report(), inputs())


def test_snapshot_notes_remain_readable_by_the_compose_prior_resolver():
    import rc_release_notes
    from compose_upgrade_prior import rc_server_reference
    result = release.snapshot(manifest(), report(), inputs())
    body = rc_release_notes.render(result, "", inputs().label, None, None, [])
    assert rc_server_reference({"tag_name": inputs().label, "body": body}) == (
        "ghcr.io/honua-io/honua-server@" + DIGEST)


@pytest.mark.parametrize("evaluated,attempt,publishes", [("1", "1", True), ("2", "2", True), ("1", "2", False), ("", "1", False)])
def test_publish_refuses_an_admission_from_an_earlier_attempt(evaluated, attempt, publishes):
    jobs = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/rc-release.yml").read_text(encoding="utf-8"))["jobs"]
    window = next(step for step in jobs["gate-window"]["steps"] if step.get("id") == "window")
    assert 'echo "evaluated_attempt=$GITHUB_RUN_ATTEMPT" >> "$GITHUB_OUTPUT"' in window["run"]
    assert jobs["gate-window"]["outputs"]["evaluated_attempt"] == "${{ steps.window.outputs.evaluated_attempt }}"
    refuse = jobs["publish"]["steps"][0]
    assert refuse["env"] == {"EVALUATED_ATTEMPT": "${{ needs.gate-window.outputs.evaluated_attempt }}"}
    env = {**os.environ, "EVALUATED_ATTEMPT": evaluated, "GITHUB_RUN_ATTEMPT": attempt}
    done = subprocess.run(["bash", "-c", refuse["run"]], env=env, capture_output=True, text=True, check=False)
    assert (done.returncode == 0) is publishes
