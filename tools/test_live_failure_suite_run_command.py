"""The suite's `run` command with the options and the case set the workflow uses when nobody chooses others."""
from __future__ import annotations

from functools import partial
import json
from pathlib import Path

import pytest
import yaml

import launch_stack_aws
from live_failure_suite import worker_job
from tools.live_failure_fake_service import OPERATOR_KEY, USUAL_IMPORT_ROWS
from tools.live_failure_fakes import BAD_IMAGE, GOOD_IMAGE, STACK_NAME
from tools.live_failure_installer_fake import TEMPLATE_URL
from tools.live_failure_lab import HA, lab
from tools.live_failure_suite import cli
from tools.live_failure_suite.cases import CASE_SETS
from tools.live_failure_suite.cause_catalogue import issues_behind
from tools.live_failure_suite.cause_evidence import IssueStates
from tools.live_failure_suite.issue_states import write_issue_states

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/live-failure-suite.yml"


@pytest.fixture
def run_command(monkeypatch, tmp_path):
    subject = lab(HA)
    monkeypatch.setattr(worker_job, "JOB_ROWS", USUAL_IMPORT_ROWS)
    monkeypatch.setenv(cli.API_KEY_VARIABLE, OPERATOR_KEY)
    monkeypatch.setattr(launch_stack_aws, "AwsJsonTransport", lambda *_: subject.aws)
    monkeypatch.setattr(cli, "http_sender", lambda: subject.service.send)
    monkeypatch.setattr(cli, "LiveInputs", partial(cli.LiveInputs, clock=subject.world.time.clock()))
    monkeypatch.setattr(cli, "InstallerUpdateScript", partial(cli.InstallerUpdateScript, run=subject.script))
    journal = tmp_path / "stacks.json"
    journal.write_text(json.dumps({"install": {"templateUrl": TEMPLATE_URL}}))
    cases = [case for ids in CASE_SETS.values() for case in ids]
    write_issue_states(IssueStates(dict.fromkeys(issues_behind(cases), "open")), tmp_path / "out")
    inputs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]["workflow_dispatch"]["inputs"]
    options = ["--stack-name", STACK_NAME, "--stack-variant", inputs["stack_variant"]["default"], "--case-set",
               inputs["case_set"]["default"], "--good-image-uri", GOOD_IMAGE, "--bad-image-uri", BAD_IMAGE,
               "--harness", "harness", "--install-journal", str(journal), "--run-token", "1-1", "--out", str(tmp_path / "out")]
    return lambda *more: cli.main(["run", *options, *more])


def test_the_workflow_s_usual_run_executes_every_case_it_planned(run_command, tmp_path):
    assert run_command("--execute") == 0, (tmp_path / "out" / "summary.md").read_text()
    report = json.loads((tmp_path / "out" / "summary.json").read_text())
    assert report["overall"] == "pass" and report["executedCount"] == report["plannedCount"] > 1


def test_a_run_nobody_asked_to_execute_touches_nothing_and_fails(run_command, tmp_path):
    assert run_command() == 1
    assert not (tmp_path / "out" / "summary.json").exists()
