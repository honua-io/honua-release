"""A soak and every other gate install refuse to start while the other is under way."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tools import gate_reservation
from tools.gate_reservation import (
    DELETION_STEP, INSTALLING_WORKFLOWS, ObservationError, refuse_during_a_soak, reserve_for_soak)
from tools.live_failure_suite.soak.candidate_runs import WORKFLOW

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
RUN = "52677561454"


class Account:
    def __init__(self) -> None:
        self.runs: dict[str, list[dict]] = {}
        self.stacks: list[str] = []
        self.jobs: list[dict] = []
        self.detectors, self.recorders = ["d"], [{"name": "r"}]

    def add_run(self, workflow: str, status: str, title: str = "x") -> None:
        self.runs.setdefault(workflow, []).append({"id": 7, "status": status, "display_title": title})

    def add_job(self, name: str, status: str, deletion: str | None = None) -> None:
        self.jobs.append({"name": name, "status": status, "steps": [{"name": DELETION_STEP, "conclusion": deletion}]})

    def read(self, path: str) -> dict:
        if path.endswith(f"/runs/{RUN}/jobs?per_page=100"):
            return {"jobs": self.jobs}
        return {"workflow_runs": self.runs.get(path.split("/workflows/")[1].split("/")[0], [])}

    def aws(self, service: str, operation: str, *_options: str) -> dict:
        return {"list-stacks": {"StackSummaries": [
            {"StackName": name, "StackStatus": "CREATE_COMPLETE"} for name in self.stacks]},
            "list-detectors": {"DetectorIds": self.detectors},
            "describe-configuration-recorders": {"ConfigurationRecorders": self.recorders}}[operation]

    def reserve(self) -> None:
        reserve_for_soak(RUN, self.aws, self.read)


@pytest.fixture
def account() -> Account:
    return Account()


@pytest.mark.parametrize("title", ["Soak, standard", "Live failure suite (custom / standard), side by side"])
@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting", "requested"])
def test_every_other_install_refuses_while_a_run_has_installs_side_by_side(account, status, title):
    account.add_run(WORKFLOW, status, title)
    with pytest.raises(ObservationError, match="run 7 has the account for itself"):
        refuse_during_a_soak(account.read)


def test_other_installs_go_on_after_a_soak_and_beside_a_verdict_or_a_run_of_the_suite(account):
    account.add_run(WORKFLOW, "completed", "Soak, standard")
    account.add_run(WORKFLOW, "pending", "Soak, standard")
    account.add_run(WORKFLOW, "in_progress", "Soak verdict on run 1")
    account.add_run(WORKFLOW, "in_progress", "Live failure suite (core / standard)")
    refuse_during_a_soak(account.read)


@pytest.mark.parametrize("workflow", INSTALLING_WORKFLOWS)
def test_a_soak_refuses_while_another_install_is_under_way(account, workflow):
    account.add_run(workflow, "completed")
    account.reserve()
    account.add_run(workflow, "queued")
    with pytest.raises(ObservationError, match=f"{workflow} run 7"):
        account.reserve()


@pytest.mark.parametrize("stack, is_own", [
    (f"honua-gate-{RUN}02", True), (f"honua-gate-{RUN}02-fis", True), (f"honua-gate-{RUN}02-Install-1", True),
    (f"honua-gate-{RUN}", False), (f"honua-gate-{RUN}3", False), (f"honua-gate-{RUN}021", False),
    ("honua-gate-ls-1-1", False), ("honua-gate-52677561455", False)])
def test_only_the_soaks_own_parts_may_be_live_beside_it(account, stack, is_own):
    account.add_job("soak part 2 of 5, sha256:d, source c", "in_progress")
    account.stacks = [stack]
    if is_own:
        account.reserve()
        return
    with pytest.raises(ObservationError, match=stack):
        account.reserve()


@pytest.mark.parametrize("shared", ["detectors", "recorders"])
def test_no_install_may_own_what_the_account_has_one_of(account, shared):
    setattr(account, shared, [])
    with pytest.raises(ObservationError, match="the first install would own"):
        account.reserve()


PART_NAMES = ["soak part {} of 5, sha256:d, source c", "live-failure-suite, install {} of 5"]


@pytest.mark.parametrize("name", PART_NAMES)
@pytest.mark.parametrize("status", ["completed", "queued"])
def test_no_install_starts_beside_one_whose_job_is_over_and_whose_stack_is_not_gone(account, name, status):
    account.add_job(name.format(1), status)
    account.add_job(name.format(2), "in_progress")
    account.stacks = [f"honua-gate-{RUN}02"]
    account.reserve()
    account.stacks.append(f"honua-gate-{RUN}01-fis")
    with pytest.raises(ObservationError, match=f"no other one starts. Left: honua-gate-{RUN}01-fis$"):
        account.reserve()


@pytest.mark.parametrize("name", PART_NAMES)
def test_no_install_starts_after_a_teardown_that_left_something_other_than_a_stack(account, name):
    account.add_job(name.format(1), "completed", "success")
    account.add_job(name.format(3), "completed", "skipped")
    account.reserve()
    account.add_job(name.format(2), "completed", "failure")
    with pytest.raises(ObservationError, match="Left: what the teardown report of '.* 2 of 5"):
        account.reserve()


def test_the_deletion_is_found_by_the_name_of_its_step():
    steps = yaml.safe_load((WORKFLOWS / WORKFLOW).read_text(encoding="utf-8"))["jobs"]["live-failure-suite"]["steps"]
    [deletion] = [step for step in steps if step.get("name") == DELETION_STEP]
    assert "tear-down" in deletion["run"]


def test_a_check_that_cannot_be_made_refuses(monkeypatch, capsys):
    def unreadable(_path):
        raise OSError("no gh")

    monkeypatch.setattr(gate_reservation.refuse_during_a_soak, "__defaults__", (unreadable,))
    assert gate_reservation.main(["refuse-during-a-soak"]) == 1
    assert "::error::refuse-during-a-soak: no gh" in capsys.readouterr().err


def test_every_workflow_that_installs_checks_before_its_first_role():
    installing = {path.name for path in WORKFLOWS.glob("*.yml")
                  if "HONUA_GATE_CFN_ROLE_ARN" in path.read_text(encoding="utf-8")}
    callers = {"candidate-round.yml", "release-gates.yml"}
    deleting = {"reap-gate-stacks.yml"}
    assert installing | callers == {*INSTALLING_WORKFLOWS, "parameter-packages.yml", WORKFLOW} | deleting
    for name in installing - callers - deleting - {WORKFLOW}:
        jobs = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]
        steps = next(iter(jobs.values()))["steps"]
        [check] = [index for index, step in enumerate(steps) if "refuse-during-a-soak" in str(step.get("run"))]
        roles = [index for index, step in enumerate(steps) if "role-to-assume" in str(step) or "lane_role" in str(step)]
        assert check < min(roles), name
        assert steps[check]["env"] == {"GH_TOKEN": "${{ github.token }}"} and "if" not in steps[check]
