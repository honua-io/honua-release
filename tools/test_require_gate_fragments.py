"""A gate check that left no readable verdict is reported as failed, whatever the other checks said."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

import require_gate_fragments as fragments
import workflow_artifacts as artifacts

RUN_URL = "https://example.test/run/1"
REQUIRED = {
    "gate-docs.yml": {"advertised-vs-actual", "ga-surface", "evidence-map-schema", "licensing-policy"},
    "gate-artifact-consume.yml": {"npm", "npm-mcp", "nuget", "pip", "terraform", "helm", "docker", "grpc-codegen"},
    "certification.yml": {"conformance-mcp", "conformance-ogc-stac"},
    "gate-upgrade.yml": {"upgrade-static-compat", "upgrade-compose-normal"},
    "gate-contract.yml": {"contract-proto", "contract-rest-sdk", "contract-suppression"},
}
# contract's fourth check hands over a job result, and upgrade counts its compose cells while assembling.
STEP_ENV = {"MCP_ROSTER_RESULT": "success", "EXPECTED_COMPOSE_CELLS": "1", "ADVISORY_GATES": "^upgrade-kind-",
            "ADVISORY_RULING": "ruling", "RELEASE_SCOPE": "{}"}


def _emit(directory: Path, gate: str, **changes) -> None:
    directory.mkdir(exist_ok=True)
    document = {"gate": gate, "status": "pass", "source": "published", "why": "checked", **changes}
    (directory / f"{gate}.json").write_text(json.dumps(document), encoding="utf-8")


def _report(workflow: str, workspace: Path, enforcement: str = "strict") -> dict:
    """Run the report job's fragment check and assembly steps as the workflow runs them."""
    env = {**os.environ, **STEP_ENV, "PLATFORM_LABEL": "2026.1-rc.1", "ENFORCEMENT": enforcement, "RUN_URL": RUN_URL,
           "GITHUB_OUTPUT": str(workspace / "output"), "GITHUB_STEP_SUMMARY": str(workspace / "summary")}
    if not (workspace / "tools").exists():
        (workspace / "tools").symlink_to(artifacts.ROOT / "tools")
    for step in artifacts.load(artifacts.WORKFLOWS / workflow)["jobs"]["report"]["steps"]:
        if step.get("name") in ("Require every expected gate fragment", "Assemble gate-report.json"):
            subprocess.run(["bash", "-c", step["run"]], cwd=workspace, env=env, check=True, capture_output=True)
    return json.loads((workspace / "out/gate-report.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("workflow", REQUIRED)
def test_a_report_with_every_check_passes(tmp_path, workflow):
    for gate in REQUIRED[workflow]:
        _emit(tmp_path / "fragments", gate)
    assert _report(workflow, tmp_path)["overallStatus"] == "pass"


@pytest.mark.parametrize("enforcement", ["strict", "bootstrap"])
@pytest.mark.parametrize("workflow,lost", [(name, gate) for name, gates in REQUIRED.items() for gate in sorted(gates)])
def test_a_report_missing_any_one_check_fails(tmp_path, workflow, lost, enforcement):
    for gate in REQUIRED[workflow] - {lost}:
        _emit(tmp_path / "fragments", gate)
    assert _report(workflow, tmp_path, enforcement)["overallStatus"] == "fail"


@pytest.mark.parametrize("workflow", REQUIRED)
def test_a_report_with_no_check_at_all_fails(tmp_path, workflow):
    assert _report(workflow, tmp_path)["overallStatus"] == "fail"


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"gate": "npm"}', '{"gate": "npm", "status": "passed"}',
                                     '{"gate": "npm", "status": ["pass"]}', '{"gate": "npm", "status": {}}',
                                     '{"gate": "pip", "status": "pass"}'])
def test_an_unreadable_or_foreign_fragment_is_replaced_by_a_failure(tmp_path, content):
    (tmp_path / "npm.json").write_text(content, encoding="utf-8")
    assert fragments.require_fragments(tmp_path, ["npm"], RUN_URL) == ["npm"]
    recorded = json.loads((tmp_path / "npm.json").read_text(encoding="utf-8"))
    assert (recorded["gate"], recorded["status"], recorded["evidence_url"]) == ("npm", "fail", RUN_URL)


@pytest.mark.parametrize("status", sorted(fragments.STATUSES))
def test_a_check_s_own_verdict_is_left_alone(tmp_path, status):
    _emit(tmp_path, "npm", status=status)
    before = (tmp_path / "npm.json").read_bytes()
    assert fragments.require_fragments(tmp_path, ["npm"], RUN_URL) == []
    assert (tmp_path / "npm.json").read_bytes() == before
