"""Exercise the candidate-lock action's verification shell: a tampered or misnamed lock never verifies."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/actions/candidate-lock/verify.sh"
LOCK = b'{"lockVersion":"platform-lock.v1"}'


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def workspace(tmp_path):
    lock_dir = tmp_path / "candidate-lock"
    lock_dir.mkdir()
    (lock_dir / "platform-manifest.yaml").write_text('platformRelease: "2026.1-rc.3"\n')
    (lock_dir / "compatibility-matrix.yaml").write_text("contracts: {}\n")
    (lock_dir / "platform-lock.json").write_bytes(LOCK)
    rederived = tmp_path / "rederived-platform-lock.json"
    rederived.write_bytes(LOCK)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir, "gh", 'echo "$*" >> "$GH_CALLS"; [ -z "${GH_REFUSES:-}" ]\n')
    # Re-derivation is the repository's own tool, tested elsewhere; this stub stands in for its output.
    _stub(bin_dir, "python", f'''if [ "$1" = tools/platform_lock_bundle.py ]; then
  while [ "$1" != --out-dir ]; do shift; done
  cp "$REDERIVED_LOCK" "$2/platform-lock.json"
else
  exec "{sys.executable}" "$@"
fi
''')
    return tmp_path, lock_dir, rederived, bin_dir


def verify(workspace, *, digest: str | None = None, **env_overrides):
    tmp_path, lock_dir, rederived, bin_dir = workspace
    actual = "sha256:" + hashlib.sha256((lock_dir / "platform-lock.json").read_bytes()).hexdigest()
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "LOCK_DIR": str(lock_dir),
           "LOCK_DIGEST": digest or actual, "SIGNER_REPOSITORY": "honua-io/honua-release",
           "REDERIVED_LOCK": str(rederived), "GH_CALLS": str(tmp_path / "gh-calls"),
           "GITHUB_OUTPUT": str(tmp_path / "outputs"), **env_overrides}
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)


def test_the_attested_re_derived_lock_with_its_digest_verifies(workspace):
    result = verify(workspace)
    assert result.returncode == 0, result.stdout + result.stderr
    tmp_path, lock_dir, _, _ = workspace
    assert f"lock_path={lock_dir}/platform-lock.json" in (tmp_path / "outputs").read_text()
    calls = (tmp_path / "gh-calls").read_text().splitlines()
    assert len(calls) == 2 and all("--signer-workflow honua-io/honua-release/.github/workflows/release-train.yml"
                                   in call for call in calls)


def test_a_tampered_lock_fails(workspace):
    _, lock_dir, _, _ = workspace
    (lock_dir / "platform-lock.json").write_bytes(LOCK.replace(b"v1", b"v2"))
    result = verify(workspace)
    assert result.returncode != 0
    assert "differs from the lock re-derived" in result.stdout


def test_a_lock_with_another_digest_fails(workspace):
    result = verify(workspace, digest="sha256:" + "0" * 64)
    assert result.returncode != 0 and "is not the dispatched" in result.stdout


def test_unattested_inputs_fail(workspace):
    result = verify(workspace, GH_REFUSES="1")
    assert result.returncode != 0 and "not attested by release-train" in result.stdout


@pytest.mark.parametrize("digest", ["latest", "sha256:ABC"])
def test_a_malformed_digest_fails(workspace, digest):
    assert verify(workspace, digest=digest).returncode != 0


def test_studio_gate_and_rc_release_use_the_shared_action():
    workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
    for name in ("gate-studio-customer-journey.yml", "rc-release.yml"):
        text = (workflows / name).read_text()
        assert "uses: ./.github/actions/candidate-lock" in text, name
        assert "gh attestation verify" not in text, name
