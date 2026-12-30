"""gate-artifact-consume's resolver: a declared terraform/gRPC artifact binds the manifest pin or resolution fails.

Runs the workflow's own resolver program (no copy) against the committed manifest and mutated copies."""
import copy
import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/gate-artifact-consume.yml"


def _step_run(job: str, *, step_id: str | None = None, name: str | None = None) -> str:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"][job]["steps"]
    for step in steps:
        if (step_id and step.get("id") == step_id) or (name and step.get("name") == name):
            return step["run"]
    raise AssertionError(f"step not found in {job}: id={step_id!r} name={name!r}")


def _write_stub(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _read_env_file(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)


def _run_consume_step(tmp_path: Path, job: str, extra_env: dict[str, str], bin_dir: Path) -> tuple[subprocess.CompletedProcess, dict[str, str]]:
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    gh_env = tmp_path / "github-env"
    gh_env.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(gh_env),
        "GITHUB_WORKSPACE": str(tmp_path / "workspace"),
        **extra_env,
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _step_run(job, step_id="consume")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    return result, _read_env_file(gh_env)


def _resolver():
    run = _step_run("resolve_pins", step_id="pins")
    return textwrap.dedent(run.split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0])


def _resolve(tmp_path, manifest):
    (tmp_path / "platform-manifest.yaml").write_text(yaml.safe_dump(manifest))
    out = tmp_path / "out.txt"
    out.write_text("")
    result = subprocess.run([sys.executable, "-c", _resolver()], cwd=tmp_path, capture_output=True, text=True,
                            env={**os.environ, "GITHUB_OUTPUT": str(out)})
    values = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    return result, values


def _manifest():
    return yaml.safe_load((ROOT / "platform-manifest.yaml").read_text())


def test_the_committed_pins_resolve_to_the_published_bindings(tmp_path):
    result, values = _resolve(tmp_path, _manifest())
    assert result.returncode == 0, result.stderr
    iac = _manifest()["components"]["honua-iac"]
    assert values["iac_archive_url"] == f"https://github.com/honua-io/honua-iac/archive/{iac['sha']}.tar.gz"
    assert values["iac_archive_sha256"] == iac["artifactSha256"]
    grpc = _manifest()["components"]["geospatial-grpc"]
    assert values["grpc_nupkg_id"] == "Geospatial.Grpc" and values["grpc_nupkg_sha256"] == grpc["artifactSha256"]


@pytest.mark.parametrize("component, key, value", [
    ("honua-iac", "artifact", "archive:https://github.com/honua-io/honua-iac/archive/" + "0" * 40 + ".tar.gz"),
    ("honua-iac", "artifactSourceRevision", "0" * 40),
    ("honua-iac", "artifactSha256", "sha256:short"),
    ("honua-iac", "artifactSha256", None),
    ("geospatial-grpc", "artifactSourceRevision", "0" * 40),
    ("geospatial-grpc", "artifactSha256", "md5:abc"),
    ("geospatial-grpc", "artifact", "nuget:bad id"),
])
def test_a_declared_artifact_with_a_wrong_binding_fails_resolution(tmp_path, component, key, value):
    manifest = copy.deepcopy(_manifest())
    if value is None:
        manifest["components"][component].pop(key)
    else:
        manifest["components"][component][key] = value
    result, values = _resolve(tmp_path, manifest)
    assert result.returncode != 0 and "not bound to its pinned sha" in result.stderr
    assert "iac_archive_url" not in values and "grpc_nupkg_id" not in values


def test_an_undeclared_artifact_leaves_the_published_attempt_empty(tmp_path):
    manifest = copy.deepcopy(_manifest())
    manifest["components"]["honua-iac"]["artifact"] = "terraform-module:honua"
    manifest["components"]["geospatial-grpc"]["artifact"] = "buf:geospatial"
    result, values = _resolve(tmp_path, manifest)
    assert result.returncode == 0, result.stderr
    assert values["iac_archive_url"] == "" and values["grpc_nupkg_id"] == ""


def test_terraform_never_extracts_a_partial_or_unverified_pinned_download():
    run = _step_run("consume-terraform", step_id="consume")
    published = run.split("Try PUBLISHED", 1)[1].split("::endgroup::", 1)[0]
    assert published.count('rm -f "$WORK/pinned-archive.tgz"') == 2      # digest mismatch and failed download
    assert 'TARBALL="$WORK/pinned-archive.tgz"; STRIP=1' in published
    assert '[ -n "$TARBALL" ] || TARBALL=' in run and "honua-iac-*.tar.gz" in run
    assert "could not be extracted" in run


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
def test_terraform_failed_pinned_download_fails_without_entering_staging(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    staging_called = tmp_path / "gh-called"
    _write_stub(bin_dir, "curl", "echo '404 Not Found' >&2\nexit 22\n")
    _write_stub(bin_dir, "gh", f"touch {staging_called}\nexit 1\n")

    result, values = _run_consume_step(tmp_path, "consume-terraform", {
        "IAC_VERSION": "0.6.4",
        "IAC_SHA": "0" * 40,
        "IAC_ARCHIVE_URL": "https://example.invalid/honua-iac-pinned.tar.gz",
        "IAC_ARCHIVE_SHA256": "sha256:" + "a" * 64,
    }, bin_dir)

    assert result.returncode == 0, result.stderr
    assert not staging_called.exists(), "failed pinned archive download fell through to Try STAGING"
    assert values["status"] == "fail"
    assert values["source"] != "staging"
    assert values["why"]


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
def test_grpc_failed_pinned_download_lowercases_version_and_never_enters_staging(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    staging_called = tmp_path / "buf-called"
    curl_args = tmp_path / "curl-args"
    _write_stub(bin_dir, "curl", f"printf '%s\\n' \"$@\" > {curl_args}\necho '404' >&2\nexit 22\n")
    _write_stub(bin_dir, "buf", f"touch {staging_called}\nexit 1\n")

    result, values = _run_consume_step(tmp_path, "consume-grpc-codegen", {
        "GRPC_VERSION": "1.7.0-RC.1",
        "GRPC_SHA": "0" * 40,
        "GRPC_NUPKG_ID": "Geospatial.Grpc",
        "GRPC_NUPKG_SHA256": "sha256:" + "b" * 64,
    }, bin_dir)

    assert result.returncode == 0, result.stderr
    expected_url = "https://api.nuget.org/v3-flatcontainer/geospatial.grpc/1.7.0-rc.1/geospatial.grpc.1.7.0-rc.1.nupkg"
    assert expected_url in curl_args.read_text(encoding="utf-8").splitlines()
    assert not staging_called.exists(), "failed pinned NuGet download fell through to Try STAGING"
    assert values["status"] == "fail"
    assert values["source"] != "staging"
    assert values["why"]


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
@pytest.mark.parametrize("source,enforcement,expected", [
    ("staging", "strict", "fail"),
    ("local", "strict", "fail"),
    ("published", "strict", "pass"),
    ("staging", "bootstrap", "pass"),
])
def test_report_strict_mode_rejects_staging_and_local_sources(tmp_path, source, enforcement, expected):
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    (fragments / "a.json").write_text(json.dumps({
        "gate": "terraform", "status": "pass", "source": source, "why": "ok",
    }), encoding="utf-8")
    output = tmp_path / "github-output"
    summary = tmp_path / "github-summary"
    output.write_text("", encoding="utf-8")
    summary.write_text("", encoding="utf-8")

    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _step_run("report", name="Assemble gate-report.json")],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
            "PLATFORM_LABEL": "2026.1-rc.3",
            "ENFORCEMENT": enforcement,
            "RUN_URL": "https://example.invalid/run/1",
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    report = json.loads((tmp_path / "out/gate-report.json").read_text(encoding="utf-8"))
    assert report["gates"][0]["decided"] == expected
    assert report["overallStatus"] == expected


def test_docker_pinned_digest_pull_records_published_source():
    run = _step_run("consume-docker", step_id="consume")
    assert 'IMG="${PINNED_SERVER_IMAGE}@${PINNED_SERVER_DIGEST}"; SOURCE=published; STATUS=have-image' in run
