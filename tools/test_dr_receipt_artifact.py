"""Contract and fail-closed tests for CI-artifact DR receipt handoff."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

import nightly_receipts as receipts

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
CANDIDATE_SHA = "a" * 40


@dataclass(frozen=True)
class IntakeCase:
    run_line: str
    artifact_name: str
    receipt_bytes: str | None
    expected: int
    candidate_ref: str = ""


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def test_dr_drill_uploads_ci_artifact_instead_of_pushing_to_evidence_repo():
    text = (WORKFLOWS / "dr-drill-local-docker.yml").read_text(encoding="utf-8")
    assert "honua-evidence" not in text
    assert "git push" not in text
    assert "git commit" not in text
    steps = _load("dr-drill-local-docker.yml")["jobs"]["publish"]["steps"]
    uploads = {
        step["with"]["name"]: step["with"]
        for step in steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    }
    receipt_upload = uploads["dr-drill-full-platform-receipt-${{ github.run_id }}-${{ github.run_attempt }}"]
    location_upload = uploads["dr-receipt-location-${{ github.run_id }}-${{ github.run_attempt }}"]
    assert receipt_upload["if-no-files-found"] == "error"
    assert location_upload["if-no-files-found"] == "error"


def test_nightly_capacity_job_keeps_receipt_url_output():
    capacity_outputs = _load("nightly-certification.yml")["jobs"]["capacity"]["outputs"]
    dr_outputs = _load("nightly-certification.yml")["jobs"]["dr"]["outputs"]
    assert capacity_outputs == {"receipt_url": "${{ steps.receipt.outputs.receipt_url }}"}
    assert dr_outputs == {"producer_run_id": "${{ steps.receipt.outputs.producer_run_id }}"}


@pytest.mark.parametrize("document", [
    None,
    {},
    {"producer_run_id": "", "run_attempt": "1", "artifact_name": "dr-drill-full-platform-receipt--1"},
    {"producer_run_id": "abc", "run_attempt": "1", "artifact_name": "dr-drill-full-platform-receipt-abc-1"},
    {"producer_run_id": "42", "run_attempt": "x", "artifact_name": "dr-drill-full-platform-receipt-42-x"},
    {"producer_run_id": "42", "run_attempt": "1", "artifact_name": "wrong-artifact"},
    {"receipt_url": "https://raw.githubusercontent.com/honua-io/honua-evidence/abc/r.json"},
])
def test_dr_producer_run_id_fails_closed_on_invalid_location(document):
    with pytest.raises(ValueError):
        receipts.dr_producer_run_id(document)


def test_dr_producer_run_id_accepts_valid_location_and_cli_rejects_empty(tmp_path):
    valid = {
        "producer_run_id": "99",
        "run_attempt": "2",
        "artifact_name": "dr-drill-full-platform-receipt-99-2",
    }
    assert receipts.dr_producer_run_id(valid) == "99"
    empty = tmp_path / "empty.json"
    empty.write_text("{}")
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools/nightly_receipts.py"), "dr-producer-run", "--location", str(empty)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.startswith("REFUSED:")


def _fake_gh(tmp_path: Path, case: IntakeCase) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "gh"
    write_receipt = (
        f"mkdir -p \"$dir\"; printf %s {case.receipt_bytes!r} > \"$dir/receipt.json\""
        if case.receipt_bytes is not None
        else "mkdir -p \"$dir\""
    )
    script.write_text(f"""#!/usr/bin/env bash
set -euo pipefail
if [ "$1" = "api" ]; then
  case "$2" in
    repos/*/actions/runs/*/artifacts*) echo {json.dumps(case.artifact_name)} ;;
    repos/*/actions/runs/*) echo {json.dumps(case.run_line)} ;;
    repos/*/actions/workflows/*) echo "42" ;;
  esac
  exit 0
fi
if [ "$1" = "run" ] && [ "$2" = "download" ]; then
  dir=""
  while [ "$#" -gt 0 ]; do
    if [ "$1" = "--dir" ]; then dir="$2"; shift 2; else shift; fi
  done
  {write_receipt}
  exit 0
fi
exit 1
""")
    script.chmod(0o755)
    return bin_dir


INTAKE_CASES = [
    IntakeCase(
        ".github/workflows/dr-drill-local-docker.yml trunk push success false dr-drill trunk",
        "dr-drill-full-platform-receipt-42-1", '{"ok":true}', 0,
    ),
    IntakeCase(
        f".github/workflows/dr-drill-local-docker.yml trunk workflow_dispatch success true dr-drill candidate {CANDIDATE_SHA}",
        "dr-drill-full-platform-receipt-42-1", '{"ok":true}', 0, CANDIDATE_SHA,
    ),
    IntakeCase(
        f".github/workflows/dr-drill-local-docker.yml trunk workflow_dispatch success true dr-drill candidate {'b' * 40}",
        "dr-drill-full-platform-receipt-42-1", '{"ok":true}', 1, CANDIDATE_SHA,
    ),
    IntakeCase(
        f".github/workflows/dr-drill-local-docker.yml trunk workflow_dispatch success true dr-drill candidate {CANDIDATE_SHA}",
        "dr-drill-full-platform-receipt-42-1", '{"ok":true}', 1,
    ),
    IntakeCase(
        ".github/workflows/dr-drill-local-docker.yml trunk push skipped false dr-drill trunk",
        "dr-drill-full-platform-receipt-42-1", '{"ok":true}', 1,
    ),
    IntakeCase(
        ".github/workflows/dr-drill-local-docker.yml trunk push failure false dr-drill trunk",
        "dr-drill-full-platform-receipt-42-1", '{"ok":true}', 1,
    ),
    IntakeCase(
        ".github/workflows/dr-drill-local-docker.yml trunk push success false dr-drill trunk",
        "", '{"ok":true}', 1,
    ),
    IntakeCase(
        ".github/workflows/dr-drill-local-docker.yml trunk push success false dr-drill trunk",
        "dr-drill-full-platform-receipt-42-1", "", 1,
    ),
    IntakeCase(
        ".github/workflows/dr-drill-local-docker.yml trunk push success false dr-drill trunk",
        "dr-drill-full-platform-receipt-42-1", None, 1,
    ),
]


@pytest.mark.skipif(os.name == "nt", reason="workflow shells require POSIX bash")
@pytest.mark.parametrize("case", INTAKE_CASES)
def test_gate_dr_artifact_intake_fails_closed(tmp_path: Path, case: IntakeCase):
    bin_dir = _fake_gh(tmp_path, case)
    output = tmp_path / "github-output"
    output.touch()
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    steps = _load("gate-dr.yml")["jobs"]["receipt"]["steps"]
    step = next(item for item in steps if item.get("name") == "Resolve the full-platform receipt location")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REPOSITORY": "honua-io/honua-release",
        "RUNNER_TEMP": str(runner_temp),
        "INPUT_URL": "",
        "PRODUCER_RUN": "42",
        "CANDIDATE_REF": case.candidate_ref,
    }
    result = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert result.returncode == case.expected, (result.stdout, result.stderr)
    if case.expected == 0:
        assert "receipt_kind=artifact" in output.read_text()
        assert (runner_temp / "dr-receipt.json").read_text() == case.receipt_bytes
