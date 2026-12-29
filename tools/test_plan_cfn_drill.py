"""The drill's images come from release manifests; an upgrade drill needs an earlier one."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest
import yaml

import plan_cfn_drill

SCRIPT = Path(__file__).with_name("fetch_prior_manifest.sh")


def manifest(path, digit):
    server = {"image": "ghcr.io/honua-io/honua-server:nightly", "platformDigests": {"arm64": f"sha256:{digit * 64}"}}
    path.write_text(yaml.safe_dump({"components": {"honua-server": server}, "installer": {"sha": digit * 40}}))
    return str(path)


def test_each_drill_installs_the_images_its_manifests_name(tmp_path, capsys):
    candidate, prior = manifest(tmp_path / "new.yaml", "2"), manifest(tmp_path / "old.yaml", "4")
    new, old = (f"ghcr.io/honua-io/honua-server@sha256:{digit * 64}" for digit in "24")
    assert plan_cfn_drill.main(["--manifest", candidate]) == 0
    assert capsys.readouterr().out == f"HONUA_DRILL_IMAGE={new}\n"
    assert plan_cfn_drill.main(["--manifest", candidate, "--prior-manifest", prior]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"HONUA_DRILL_IMAGE={old}", f"HONUA_DRILL_CANDIDATE_IMAGE={new}",
        f"HONUA_DRILL_PRIOR_INSTALLER={'4' * 40}", f"HONUA_DRILL_CANDIDATE_INSTALLER={'2' * 40}"]


def test_an_upgrade_needs_the_installer_commit_of_the_earlier_release(tmp_path, capsys):
    candidate, prior = manifest(tmp_path / "new.yaml", "2"), tmp_path / "old.yaml"
    manifest(prior, "4")
    prior.write_text(yaml.safe_dump({key: value for key, value in yaml.safe_load(prior.read_text()).items() if key != "installer"}))
    assert plan_cfn_drill.main(["--manifest", candidate, "--prior-manifest", str(prior)]) == 1
    assert "names no installer commit" in capsys.readouterr().err


def test_the_candidate_is_no_earlier_release_of_itself(tmp_path, capsys):
    candidate = manifest(tmp_path / "new.yaml", "2")
    assert plan_cfn_drill.main(["--manifest", candidate, "--prior-manifest", candidate]) == 1
    assert "runs the candidate's image" in capsys.readouterr().err


@pytest.mark.parametrize(("release", "code"), [("", 1), ("honua-2027.1", 0)])
def test_without_an_earlier_release_no_manifest_is_fetched(tmp_path, release, code):
    calls = tmp_path / "calls"
    for name, body in (("python3", f"echo '{release}'"), ("gh", f"echo \"$@\" > '{calls}'")):
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    environment = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_REPOSITORY": "owner/repo"}
    done = subprocess.run(["bash", str(SCRIPT), str(tmp_path / "out")], env=environment, capture_output=True, text=True)
    assert done.returncode == code and calls.exists() == (code == 0)
    assert code == 0 or "no upgrade to verify" in done.stdout
