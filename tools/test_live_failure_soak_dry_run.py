"""A dry run shows that the matrix, the reports and the verdict work together, and never counts as a soak."""

from __future__ import annotations

import io
import json
from pathlib import Path
import zipfile

import pytest
import yaml

from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak import command
from tools.live_failure_suite.soak.candidate_runs import DRY_RUN_TITLE, INSTALL_STEP, SOAK_STEP, RunSource, ServerImage
from tools.live_failure_suite.soak.combined import ImageVerdict, Question
from tools.live_failure_suite.soak.dry_run import PLAN_FILE, STOP_STEP, plan_reader, problems_of_dry_run
from tools.live_failure_suite.soak.plan import SoakRequest, draw_plan
from tools.test_live_failure_soak_candidate_runs import DIGEST, IMAGE, FakeGitHub

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "live-failure-suite.yml"
STOPPED = [(STOP_STEP, "failure"), (INSTALL_STEP, "skipped"), (SOAK_STEP, "skipped")]
RUN = 2


class DryRun(FakeGitHub):
    """Two soak jobs of one run, each with the plan its part would have uploaded."""

    def __init__(self) -> None:
        super().__init__()
        self.add_run(RUN, f"Soak, high-availability{DRY_RUN_TITLE}")
        self.plans = {f"20{part}-1": self.plan(part) for part in (1, 2)}

    @staticmethod
    def plan(part: int, **facts) -> dict:
        return {**draw_plan(SoakRequest(7, 170, StackVariant.HIGH_AVAILABILITY, part)).to_dict(), "parts": 2, **facts}

    def download(self, path: str) -> bytes:
        content, token = io.BytesIO(), path.split("/")[-2]
        with zipfile.ZipFile(content, "w") as archive:
            if token in self.plans:
                archive.writestr(PLAN_FILE, json.dumps(self.plans[token]))
        return content.getvalue()

    def verdict(self) -> dict:
        return ImageVerdict(Question(RUN, DIGEST), self.found()).to_dict()

    def problems(self) -> str:
        source = RunSource("owner/repo", self.read, self.download)
        return "; ".join(problems_of_dry_run(self.verdict(), plan_reader(source, RUN)))


@pytest.fixture
def dry_run() -> DryRun:
    subject = DryRun()
    subject.add_part(RUN, 1, steps=STOPPED)
    subject.add_part(RUN, 2, steps=STOPPED)
    return subject


def test_a_dry_run_that_worked_is_no_soak_and_its_verdict_is_a_fail(dry_run):
    verdict = dry_run.verdict()
    assert dry_run.problems() == "" and verdict["overall"] == "fail" and not verdict["attempts"]
    assert [item["part"] for item in verdict["notCounted"]] == [1, 2]


def test_a_part_that_ran_again_is_checked_too(dry_run):
    dry_run.add_part(RUN, 2, 2, steps=STOPPED)
    assert dry_run.problems() == "attempt 202-2 left no plan in its report"
    dry_run.plans["202-2"] = dry_run.plan(2)
    assert dry_run.problems() == ""


@pytest.mark.parametrize("plans, problem", [
    ({"202-1": None}, "attempt 202-1 left no plan in its report; parts without a plan: 2"),
    ({"202-1": DryRun.plan(1)}, "the report of attempt 202-1 has the plan of part 1; parts without a plan: 2"),
    ({"202-1": DryRun.plan(2, seed=8)}, "the parts differ in seed"),
    ({"201-1": DryRun.plan(1, parts=3), "202-1": DryRun.plan(2, parts=3)}, "parts without a plan: 3")])
def test_a_report_that_a_soak_could_not_use_is_named(dry_run, plans, problem):
    dry_run.plans = {token: plan for token, plan in {**dry_run.plans, **plans}.items() if plan}
    assert dry_run.problems() == problem


@pytest.mark.parametrize("facts", [
    {"steps": []}, {"steps": [("Set up job", "success")]}, {"steps": STOPPED[:2]},
    {"steps": [], "status": "in_progress", "conclusion": None}, {"steps": STOPPED, "status": "in_progress"}])
@pytest.mark.parametrize("image", [IMAGE, ServerImage(DIGEST, "2" * 40)])
def test_a_dry_run_is_no_attempt_of_any_server_however_it_ended(facts, image):
    subject = DryRun()
    subject.add_part(RUN, 1, image=image, **facts)
    found = subject.found()
    assert not found.attempts and not found.of_other_servers
    assert [item.part for item in found.not_counted] == ([1] if image == IMAGE else [])


def test_a_part_whose_runner_was_lost_is_named(dry_run):
    dry_run.jobs[RUN].pop()
    dry_run.add_part(RUN, 2, steps=[])
    assert "part 2 did not end where a dry run stops: it is part of a dry run, but" in dry_run.problems()


@pytest.mark.parametrize("ended", ["success", "failure", "cancelled"])
def test_the_title_of_a_dry_run_hides_no_part_that_began_its_install(dry_run, ended):
    dry_run.jobs[RUN].pop()
    dry_run.add_part(RUN, 2, steps=[(INSTALL_STEP, ended), (SOAK_STEP, "skipped")])
    assert [item.token for item in dry_run.found().attempts] == ["202-1"]
    assert "the verdict counts the dry run as a soak: 202-1" in dry_run.problems()


def test_a_part_that_ended_elsewhere_and_a_run_without_parts_are_named(dry_run):
    dry_run.jobs[RUN].pop()
    dry_run.add_part(RUN, 2, steps=[("Install Python dependencies", "failure"), *STOPPED[1:]])
    assert "part 2 did not end where a dry run stops: " in dry_run.problems()
    assert "no part of the dry run left a plan" in DryRun().problems()


def test_a_verdict_that_does_not_fail_is_named(dry_run):
    verdict = {**dry_run.verdict(), "overall": "pass"}
    assert problems_of_dry_run(verdict, dry_run.plans.get) == ["the verdict on a dry run is pass and not fail"]


def test_the_command_reads_the_written_verdict_and_says_what_it_found(dry_run, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(command, "gh_json", dry_run.read)
    monkeypatch.setattr(command, "gh_bytes", dry_run.download)
    (tmp_path / command.VERDICT_FILE).write_text(json.dumps(dry_run.verdict()), encoding="utf-8")
    asked = ["check-dry-run", "--out", str(tmp_path)]
    assert command.main(asked) == 0 and command.DRY_RUN_WORKED in capsys.readouterr().out
    dry_run.plans.clear()
    assert command.main(asked) == 1 and "left no plan" in capsys.readouterr().out


def test_the_workflow_stops_a_dry_run_before_anything_that_can_reach_aws():
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    steps = jobs["live-failure-suite"]["steps"]
    [stop] = [number for number, step in enumerate(steps) if step.get("name") == STOP_STEP]
    assert steps[stop]["if"] == "inputs.soak_dry_run" and steps[stop]["run"].rstrip().endswith("exit 1")
    before = str(steps[:stop])
    assert "configure-aws-credentials" not in before and "gate-roles" not in before
    planned = [step for step in steps[:stop] if "soak/command.py plan" in str(step.get("run"))]
    assert len(planned) == 1
    for step in steps[stop + 1:]:
        condition = step.get("if", "")
        runs_after_a_failure = "always()" in condition or "failure()" in condition
        assert not runs_after_a_failure or "install.outcome" in condition or "aws" not in str(step).lower(), step


def test_the_workflow_checks_a_dry_run_after_its_verdict():
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["soak-verdict"]["steps"]
    commands = [str(step.get("run", "")) for step in steps]
    [judged], [checked] = ([number for number, command in enumerate(commands) if name in command]
                           for name in ("command.py combine", "command.py check-dry-run"))
    assert judged < checked and steps[checked]["if"] == "always() && inputs.soak_dry_run"
    assert "pipefail" in commands[checked]
