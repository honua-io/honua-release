"""The advisory Kubernetes upgrade workflow reports admission without provisioning."""

import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

from test_upgrade_lock_binding import _case, binding


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/gate-upgrade.yml"


def kind_steps():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["kind-upgrade"]["steps"]


@pytest.mark.parametrize("failure", [None, "candidate-attestation", "prior-attestation", "ref", "source", "digest"])
def test_signed_discovery_requires_both_exact_locks_and_selected_candidate_inputs(tmp_path, failure):
    prior_path, candidate_fixture, _ = _case(tmp_path)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "upgrade_lock_binding.py").symlink_to(Path(binding.__file__).resolve())
    (tools / "check_upgrade.py").write_text('print("honua-fixture")\n')
    (tools / "validate_platform_lock.py").write_text('import pathlib, sys\nassert pathlib.Path(sys.argv[1]).is_file()\n')
    candidate = binding.load(candidate_fixture)
    candidate["sourceInputs"] = {}
    for name, filename in (("platformManifest", "platform-manifest.yaml"), ("compatibilityMatrix", "compatibility-matrix.yaml")):
        path = tmp_path / filename
        path.write_text("input: candidate\n")
        candidate["sourceInputs"][name] = {"sha256": binding.bytes_digest(path)}
    if failure == "source":
        (tmp_path / "compatibility-matrix.yaml").write_text("input: stale\n")
    candidate_path = tmp_path / "_locks/candidate/platform-lock.json"
    candidate_path.parent.mkdir(parents=True)
    candidate_path.write_text(json.dumps(candidate))
    github = tmp_path / "gh"
    github.write_text('''#!/bin/sh
if [ "$1" = release ]; then
  mkdir -p _locks/prior && cp "$TEST_PRIOR_LOCK" _locks/prior/platform-lock.json
elif [ "$1" = attestation ]; then
  [ "$3" != "$TEST_UNVERIFIABLE_LOCK" ] || exit 1
  case "$*" in *"--source-ref $TEST_SIGNED_REF") ;; *--source-ref*) exit 1 ;; esac
else
  exit 1
fi
''')
    github.chmod(0o755)
    unverifiable_paths = {
        "candidate-attestation": "_locks/candidate/platform-lock.json",
        "prior-attestation": "_locks/prior/platform-lock.json",
    }
    outputs = tmp_path / "outputs"
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(outputs),
        "GITHUB_REPOSITORY": "honua-io/honua-release",
        "LOCK_RUN_ID": "42",
        "LOCK_DIGEST": "sha256:" + "0" * 64 if failure == "digest" else binding.bytes_digest(candidate_path),
        "TEST_PRIOR_LOCK": str(prior_path),
        "TEST_SIGNED_REF": "refs/heads/other" if failure == "ref" else "refs/heads/trunk",
        "TEST_UNVERIFIABLE_LOCK": unverifiable_paths.get(failure, ""),
    }
    discovery = next(step for step in kind_steps() if step.get("id") == "images")
    subprocess.run(["bash", "-euo", "pipefail", "-c", discovery["run"]], env=env, cwd=tmp_path, check=True)

    signed_pair = tmp_path / "kind-signed-pair.json"
    if failure:
        assert outputs.read_text() == "verified=0\n"
        assert not signed_pair.exists()
    else:
        assert outputs.read_text() == "verified=1\n"
        identities = json.loads(signed_pair.read_text())
        for role, path in (("prior", prior_path), ("candidate", candidate_path)):
            assert identities[role]["lockDigest"] == binding.bytes_digest(path)
            assert identities[role]["chart"] == binding.chart_binding(binding.load(path))


@pytest.mark.parametrize(
    "pair,verified,cross_release,fallback_ready,identity,reason",
    [
        ("published-release", "1", "yes", False, "signed-locks", "retained PostgreSQL restore proof"),
        ("published-release", "1", "no", False, "signed-locks", "same server image"),
        ("published-release", "0", "no", True, "manifest-discovery", "signed prior/candidate platform locks"),
        ("trunk-candidate", "1", "yes", True, "manifest-discovery", "signed prior/candidate platform locks"),
        ("trunk-candidate", "0", "no", False, "unavailable", "historical baseline unavailable"),
    ],
)
def test_kind_admission_reports_blocked_without_deploying(
    tmp_path, pair, verified, cross_release, fallback_ready, identity, reason
):
    runtime_calls = tmp_path / "runtime-calls"
    for command in ("docker", "helm", "kind", "kubectl"):
        executable = tmp_path / command
        executable.write_text('#!/bin/sh\nprintf "%s\\n" "$0" >> "$RUNTIME_CALLS"\nexit 1\n')
        executable.chmod(0o755)
    fallback = {"ready": "1" if fallback_ready else "0", "why": "historical baseline unavailable"}
    if fallback_ready:
        fallback.update(prior="historical-image", candidate="manifest-candidate", prior_helm_sha="historical-chart")
    if verified != "1" or pair == "trunk-candidate":
        (tmp_path / "kind-pair.json").write_text(json.dumps(fallback))
    else:
        signed = {
            role: {
                "image": "locked-prior-image" if role == "prior" or cross_release == "no" else "locked-candidate-image",
                "lockDigest": f"{role}-lock",
                "chart": {"sha256": f"{role}-chart-bytes"},
            }
            for role in ("prior", "candidate")
        }
        (tmp_path / "kind-signed-pair.json").write_text(json.dumps(signed))
    outputs = tmp_path / "outputs"
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RUNTIME_CALLS": str(runtime_calls),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(outputs),
        "PAIR": pair,
        "SCENARIO": "normal" if pair == "published-release" else "rollback-failure",
        "SIGNED_VERIFIED": verified,
    }
    admission = next(step for step in kind_steps() if step.get("id") == "admission")
    subprocess.run(["bash", "-euo", "pipefail", "-c", admission["run"]], env=env, cwd=tmp_path, check=True)

    receipt = json.loads((tmp_path / "kind-upgrade-admission.json").read_text())
    assert receipt["status"] == "blocked"
    assert receipt["phase"] == "admission"
    assert receipt["runtimeExecuted"] is False
    assert receipt["certifiedReleasePair"] is False
    assert receipt["priorSource"] == pair
    assert receipt["scenario"] == env["SCENARIO"]
    assert receipt["identitySource"] == identity
    assert reason in receipt["why"]
    if identity == "signed-locks":
        assert receipt["identities"]["prior"]["lockDigest"] == "prior-lock"
        assert receipt["identities"]["prior"]["chart"]["sha256"] == "prior-chart-bytes"
        assert receipt["identities"]["candidate"]["lockDigest"] == "candidate-lock"
        assert receipt["identities"]["candidate"]["chart"]["sha256"] == "candidate-chart-bytes"
    if identity == "manifest-discovery":
        assert receipt["identities"]["prior"] == "historical-image"
        assert "lockDigest" not in str(receipt["identities"])
    assert outputs.read_text().splitlines() == ["status=blocked", f"why={receipt['why']}"]
    assert not runtime_calls.exists()


def test_kind_workflow_uploads_admission_without_runtime_or_attestation():
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["kind-upgrade"]
    assert job["permissions"] == {"contents": "read", "actions": "read", "attestations": "read"}
    steps = job["steps"]
    for step in steps:
        assert not step.get("uses", "").startswith(
            ("helm/kind-action", "azure/setup-helm", "actions/attest-build-provenance")
        )
        for command in ("docker ", "helm install", "helm upgrade", "kubectl ", "redis:", "ConnectionEncryption__MasterKey"):
            assert command not in step.get("run", "")
    upload = next(step for step in steps if step.get("name") == "Upload admission evidence")
    assert upload["with"]["path"] == "${{ runner.temp }}/kind-upgrade-admission.json"
    for fragment in (step for step in steps if step.get("uses") == "./.github/actions/gate-fragment"):
        assert fragment["with"]["status"] == "${{ steps.admission.outputs.status || 'fail' }}"
