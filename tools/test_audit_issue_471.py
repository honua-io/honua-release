from pathlib import Path
import json
import os
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


def test_rel_001_dependency_security_receipts_are_not_excluded_without_coverage():
    policy = yaml.safe_load((ROOT / "certification/security-checks.yaml").read_text())
    assert policy == {}


def test_rel_002_image_gates_bind_scans_to_manifest_digest():
    for name in ("gate-security.yml", "gate-sbom.yml"):
        workflow = (ROOT / ".github/workflows" / name).read_text()
        if name == "gate-security.yml":
            # honua-console ships a static bundle (no image); its own trunk Trivy fs job scans it.
            assert "component: [honua-server]" in workflow
            assert "architecture: [amd64, arm64]" in workflow
            assert "c['platformDigests']['${{ matrix.architecture }}']" in workflow
        else:
            assert "architecture: [amd64, arm64]" in workflow
            assert "c['platformDigests']['${{ matrix.architecture }}']" in workflow


def test_rel_003_promotion_passes_minting_time_to_freshness_check():
    workflow = (ROOT / ".github/workflows/promote.yml").read_text()
    assert '--certification-time "${{ steps.train.outputs.updated_at }}"' in workflow


def test_rel_004_security_findings_is_a_required_train_gate():
    train = _workflow("release-train.yml")["jobs"]
    security = _workflow("gate-security.yml")["jobs"]
    assert train["gate_security"]["uses"] == "./.github/workflows/gate-security.yml"
    assert train["gate_security"]["if"] == "${{ !inputs.freeze_only }}"
    assert security["findings"]["uses"] == "./.github/workflows/gate-security-findings.yml"
    assert "findings" in security["report"]["needs"]
    report = next(s for s in train["report"]["steps"] if "S_SECURITY_FINDINGS" in s.get("env", {}))
    assert report["env"]["S_SECURITY_FINDINGS"] == "${{ needs.gate_security.outputs.findings_status || 'fail' }}"
    assert "security-findings|$S_SECURITY_FINDINGS" in report["run"]


def _workflow(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text())


def _step(workflow, job, name):
    return next(s for s in _workflow(workflow)["jobs"][job]["steps"] if s.get("name") == name)


def _run(script, tmp_path, env=None):
    return subprocess.run(["bash", "-c", script], cwd=tmp_path,
                          env={**os.environ, **(env or {})}, capture_output=True, text=True, timeout=15)


def _fragment_names(workflow):
    if workflow == "gate-security.yml":
        return [f"security-image-{c}-{a}" for c in ("honua-server",)
                for a in ("amd64", "arm64")] + ["security-repo"]
    return ["sbom-platform", "sbom-server-image-amd64", "sbom-server-image-arm64"]


@pytest.mark.parametrize("workflow,problem", [
    (workflow, problem)
    for workflow in ("gate-security.yml", "gate-sbom.yml")
    for problem in ("none", "empty", "duplicate", "unexpected", "failed-image", "failed-other",
                    *[f"missing:{name}" for name in _fragment_names(workflow)])
])
@pytest.mark.parametrize("enforcement", ["strict", "bootstrap"])
def test_scan_reports_cannot_pass_partial_duplicate_or_failed_coverage(tmp_path, workflow, problem, enforcement):
    names = _fragment_names(workflow)
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    selected = [name for name in names if problem != f"missing:{name}"]
    if problem == "empty":
        selected = []
    if problem == "duplicate":
        selected = selected + [names[0]]
    if problem == "unexpected":
        selected = selected[:-1] + ["unexpected-scan"]
    for i, name in enumerate(selected):
        (fragments / f"{i}.json").write_text(json.dumps({"gate": name, "status": "pass", "why": "tested"}))
    step = _step(workflow, "report", "Assemble gate-report.json")
    env = {"PLATFORM_LABEL": "2026.1-rc.1", "ENFORCEMENT": enforcement, "SEVERITY": "CRITICAL",
           "RUN_URL": "https://example.test/run/1", "GITHUB_OUTPUT": str(tmp_path / "output"),
           "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
           "IMAGE_RESULT": "failure" if problem == "failed-image" else "success",
           "OTHER_RESULT": "failure" if problem == "failed-other" else "success",
           "FINDINGS_RESULT": "success", "FINDINGS_STATUS": "pass"}
    result = _run(step["run"], tmp_path, env)
    assert result.returncode == 0, result.stderr
    report = json.loads((tmp_path / "out/gate-report.json").read_text())
    assert (report["overallStatus"] == "pass") == (problem == "none"), report


@pytest.mark.parametrize("enforcement", ["strict", "bootstrap"])
@pytest.mark.parametrize("result,status", [
    ("success", "pass"), ("success", ""), ("success", "fail"), ("success", "blocked"),
    ("failure", "pass"), ("cancelled", "pass"), ("skipped", "pass"), ("", "pass"),
])
def test_passing_scans_require_successful_findings_verification(tmp_path, enforcement, result, status):
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    for name in _fragment_names("gate-security.yml"):
        (fragments / f"{name}.json").write_text(json.dumps({"gate": name, "status": "pass", "why": "tested"}))
    step = _step("gate-security.yml", "report", "Assemble gate-report.json")
    env = {"PLATFORM_LABEL": "2026.1-rc.1", "ENFORCEMENT": enforcement, "SEVERITY": "CRITICAL",
           "RUN_URL": "https://example.test/run/1", "GITHUB_OUTPUT": str(tmp_path / "output"),
           "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "IMAGE_RESULT": "success",
           "OTHER_RESULT": "success", "FINDINGS_RESULT": result, "FINDINGS_STATUS": status}
    executed = _run(step["run"], tmp_path, env)
    assert executed.returncode == 0, executed.stderr
    expected = "pass" if (result, status) == ("success", "pass") else "fail"
    report = json.loads((tmp_path / "out/gate-report.json").read_text())
    assert report["overallStatus"] == expected
    assert next(g for g in report["gates"] if g["gate"] == "security-findings")["status"] == expected
    assert f"findings_status={expected}\n" in (tmp_path / "output").read_text()


@pytest.mark.parametrize("workflow,job,component,architecture", [
    ("gate-security.yml", "image-scan", component, architecture)
    for component in ("honua-server", "honua-console") for architecture in ("amd64", "arm64")
] + [("gate-sbom.yml", "image-sbom", "honua-server", architecture) for architecture in ("amd64", "arm64")])
def test_image_resolvers_use_child_digest_instead_of_tag_or_index(tmp_path, workflow, job, component, architecture):
    children = {"amd64": "sha256:" + "a" * 64, "arm64": "sha256:" + "b" * 64}
    manifest = {"components": {component: {"image": "registry.example:5000/honua/image:mutable",
                                          "digest": "sha256:" + "c" * 64, "platformDigests": children}}}
    (tmp_path / "platform-manifest.yaml").write_text(yaml.safe_dump(manifest))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python").symlink_to(sys.executable)
    step_name = "Resolve pinned component image" if job == "image-scan" else "Resolve pinned server image"
    script = _step(workflow, job, step_name)["run"]
    script = script.replace("${{ matrix.component }}", component).replace("${{ matrix.architecture }}", architecture)
    output = tmp_path / "output"
    result = _run(script, tmp_path, {"PATH": f"{bindir}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(output)})
    assert result.returncode == 0, result.stderr
    assert output.read_text().strip() == f"image=registry.example:5000/honua/image@{children[architecture]}"


@pytest.mark.parametrize("architecture", ["amd64", "arm64"])
@pytest.mark.parametrize("exit_code,status,found", [(0, "pass", "4 components"), (1, "fail", "2 of 3 packages are missing")])
def test_sbom_scans_each_exact_child_and_takes_the_dependency_verdict(tmp_path, architecture, exit_code, status, found):
    """Execute the workflow command boundary without pulling or scanning a real image."""
    image = "ghcr.io/honua-io/honua-server@sha256:" + "b" * 64
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls.jsonl"
    script = f'''#!{sys.executable}
import json, os, pathlib, sys
with open(os.environ["CALLS"], "a") as output:
    output.write(json.dumps([pathlib.Path(sys.argv[0]).name, *sys.argv[1:]]) + "\\n")
if pathlib.Path(sys.argv[0]).name == "syft":
    for arg in sys.argv[1:]:
        if arg.startswith(("cyclonedx-json=", "spdx-json=")):
            pathlib.Path(arg.split("=", 1)[1]).write_text(json.dumps({{"components": [{{"name": "example"}}]}}))
if pathlib.Path(sys.argv[0]).name == "python":
    print("{found}")
    sys.exit({exit_code})
'''
    for command in ("docker", "syft", "python"):
        executable = bindir / command
        executable.write_text(script)
        executable.chmod(0o755)
    step = _step("gate-sbom.yml", "image-sbom", "SBOM the server image (CycloneDX + SPDX)")
    run = step["run"].replace("${{ steps.img.outputs.image }}", image).replace("${{ matrix.architecture }}", architecture)
    result = _run(run, tmp_path, {"PATH": f"{bindir}:{os.environ['PATH']}", "CALLS": str(calls),
                                "GH_TOKEN": "test-only", "GITHUB_ENV": str(tmp_path / "env")})
    assert result.returncode == 0, result.stderr
    recorded_env = (tmp_path / "env").read_text()
    assert f"status={status}\n" in recorded_env and found in recorded_env
    recorded = [json.loads(line) for line in calls.read_text().splitlines()]
    pull = next(args for args in recorded if args[:2] == ["docker", "pull"])
    scan = next(args for args in recorded if args[0] == "syft")
    for command in (pull, scan):
        assert command[command.index("--platform") + 1] == f"linux/{architecture}"
        assert image in command
    check = next(args for args in recorded if args[0] == "python")
    assert check[1] == "tools/image_dependency_bom.py"
    assert check[check.index("--architecture") + 1] == architecture
    scanned = next(arg.split("=", 1)[1] for arg in scan if arg.startswith("cyclonedx-json="))
    assert check[check.index("--scan") + 1] == scanned


def test_findings_permissions_are_available_through_both_train_callers():
    required = _workflow("gate-security-findings.yml")["permissions"]
    train = _workflow("release-train.yml")["permissions"]
    nightly = _workflow("nightly-certification.yml")["jobs"]["train"]["permissions"]
    security = _workflow("gate-security.yml")["permissions"]
    for caller in (security, train, nightly):
        for scope, level in required.items():
            assert caller.get(scope) in (level, "write"), f"missing caller permission: {scope}"
