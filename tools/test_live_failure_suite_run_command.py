"""The suite's `run` command with the options and the case set the workflow uses when nobody chooses others."""
from __future__ import annotations

from functools import partial
import json
import os
from pathlib import Path
import re
import shlex

import pytest
import yaml

import launch_stack_aws
from live_failure_suite import worker_job
from tools.live_failure_fake_service import OPERATOR_KEY, USUAL_IMPORT_ROWS
from tools.live_failure_fakes import BAD_IMAGE, GOOD_IMAGE, RUN_ID
from tools.live_failure_installer_fake import TEMPLATE_URL
from tools.live_failure_lab import HA, lab
from tools.live_failure_suite import cli
from tools.live_failure_suite.cases import CASE_SETS
from tools.live_failure_suite.cause_catalogue import issues_behind
from tools.live_failure_suite.cause_evidence import IssueStates
from tools.live_failure_suite.image_inputs import IMAGE_INPUTS
from tools.live_failure_suite.issue_states import write_issue_states

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/live-failure-suite.yml"
SCRIPT = "tools/live_failure_suite/cli.py "
CHOSEN = {"good_image_uri": GOOD_IMAGE, "bad_image_uri": BAD_IMAGE}


def workflow_variables(workflow: dict) -> dict[str, str]:
    """The job's own variables and those its first step hands on, for a run started with only the images filled in."""
    inputs = {name: CHOSEN.get(name) or item.get("default", "")
              for name, item in workflow[True]["workflow_dispatch"]["inputs"].items()}
    images = {variable: inputs[name] for name, variable in IMAGE_INPUTS.items()}
    return images | {name: re.sub(r"\$\{\{ inputs\.(\w+) \}\}", lambda found: inputs[found[1]], value)
                     for name, value in workflow["jobs"]["live-failure-suite"]["env"].items()}


def run_arguments(workflow: dict) -> list[str]:
    [script] = [step["run"] for step in workflow["jobs"]["live-failure-suite"]["steps"] if f"{SCRIPT}run " in step.get("run", "")]
    [command] = [line for line in script.replace("\\\n", " ").splitlines() if SCRIPT in line]
    return shlex.split(os.path.expandvars(command.split(SCRIPT, 1)[1]))


@pytest.fixture
def arguments(monkeypatch, tmp_path):
    subject = lab(HA)
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for name, value in {**workflow_variables(workflow), "INSTALL_ID": RUN_ID, "GITHUB_RUN_ATTEMPT": "1",
                        "RUNNER_TEMP": str(tmp_path), "GITHUB_STEP_SUMMARY": str(tmp_path / "step-summary.md"),
                        cli.API_KEY_VARIABLE: OPERATOR_KEY}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(worker_job, "JOB_ROWS", USUAL_IMPORT_ROWS)
    monkeypatch.setattr(launch_stack_aws, "AwsJsonTransport", lambda *_: subject.aws)
    monkeypatch.setattr(cli, "http_sender", lambda: subject.service.send)
    monkeypatch.setattr(cli, "LiveInputs", partial(cli.LiveInputs, clock=subject.world.time.clock()))
    monkeypatch.setattr(cli, "InstallerUpdateScript", partial(cli.InstallerUpdateScript, run=subject.script))
    (tmp_path / "gate-stack").mkdir()
    (tmp_path / "gate-stack/stacks.json").write_text(json.dumps({"install": {"templateUrl": TEMPLATE_URL}}))
    cases = [case for ids in CASE_SETS.values() for case in ids]
    write_issue_states(IssueStates(dict.fromkeys(issues_behind(cases), "open")), tmp_path / "live-failure-suite")
    return run_arguments(workflow)


def test_the_workflow_s_usual_run_executes_every_case_it_planned(arguments, tmp_path):
    out = tmp_path / "live-failure-suite"
    assert cli.main(arguments) == 0, (out / "summary.md").read_text()
    report = json.loads((out / "summary.json").read_text())
    assert report["overall"] == "pass" and report["executedCount"] == report["plannedCount"] > 1
    assert (tmp_path / "step-summary.md").read_text() == (out / "summary.md").read_text()


def test_a_run_nobody_asked_to_execute_touches_nothing_and_fails(arguments, tmp_path):
    assert cli.main([item for item in arguments if item != "--execute"]) == 1
    assert not (tmp_path / "live-failure-suite/summary.json").exists()
