"""Whatever a soak finds makes it red, also what the suite itself did or was refused."""

from __future__ import annotations

import pytest

from tools.live_failure_lab import refuse, small_import  # noqa: F401
from tools.live_failure_soak_lab import SoakLab, soak_lab
from tools.live_failure_suite.gate_stack import GateStack
from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak import steady_load
from tools.live_failure_suite.soak.procedures import DatabaseStopped
from tools.live_failure_suite.soak.report import UNVERIFIED_WRITES
from tools.live_failure_suite.soak.runner import SoakRunner

FIRST_CASE_ENDS = 316.0


@pytest.fixture(autouse=True)
def quick_steady_imports(monkeypatch):
    monkeypatch.setattr(steady_load, "IMPORT_ROWS", 100)


def red(summary: dict) -> str:
    assert summary["overall"] == "fail" and summary["reasons"], summary
    return "; ".join(summary["reasons"])


def test_an_alarm_that_says_nobody_is_served_while_one_of_two_tasks_is_lost_is_red():
    subject = soak_lab(StackVariant.HIGH_AVAILABILITY)
    subject.world.time.after(200, subject.aws._report_site_down)
    assert "OpsAlarmSiteDown" in red(subject.soak("ecs_task_kill").summary())


@pytest.mark.parametrize("at", [FIRST_CASE_ENDS - 100, FIRST_CASE_ENDS + 100])
def test_an_inbox_entry_nobody_expected_is_red_in_and_outside_a_case(at):
    subject = soak_lab()
    subject.world.time.after(at, lambda: subject.world.find("import-data-lost"))
    assert "import-data-lost" in red(subject.soak("ecs_task_kill").summary())


def test_a_stopped_watchdog_explained_as_fine_is_red():
    subject = soak_lab()
    subject.aws.watchdog_explanation = "Everything is fine."
    assert "watchdog_stopped" in red(subject.soak("watchdog_stopped").summary())


def test_a_soak_that_runs_out_of_time_says_so():
    subject = soak_lab()
    subject.minutes = 60
    summary = subject.soak("ecs_task_kill", "whole_service_stop", "database_stopped").summary()
    unreached = [item["number"] for item in summary["injections"] if item["outcome"] == "not_reached"]
    assert unreached and f"no time was left to start injection {unreached[0]}" in red(summary)


def test_a_server_that_heals_only_because_the_suite_helped_is_red_and_the_record_names_the_help(monkeypatch):
    """The recovery that is measured then is the suite's own work, so self-healing is not proven."""
    confirm = DatabaseStopped.confirm_fault

    def confirm_and_help(self):
        confirm(self)
        self.harness.aws("rds", "start-db-instance", "--db-instance-identifier", self._database)

    monkeypatch.setattr(DatabaseStopped, "confirm_fault", confirm_and_help)
    subject = soak_lab()
    subject.aws.watchdog_acts = False
    summary = subject.soak("database_stopped").summary()
    assert "operator action detected: 1" in red(summary)
    assert summary["injections"][0]["case"]["notes"]["changesBeforeRecovery"] == ["rds:start-db-instance"]


def refuse_a_read(subject: SoakLab, *operation: str) -> None:
    subject.aws.overrides[operation] = refuse(*operation, "AccessDenied")


def test_a_refused_call_during_the_soak_is_recorded_and_red():
    subject = soak_lab()
    subject.issue_state = "closed"
    refuse_a_read(subject, "logs", "filter-log-events")
    subject.world.time.after(FIRST_CASE_ENDS + 30, subject.aws.overrides.clear)
    summary = subject.soak("ecs_task_kill").summary()
    call = summary["refusedCalls"][0]
    assert "rig_fault" in red(summary) and "refusedStep" not in summary
    assert call["code"] == "AccessDenied" and call["at"] and call["called"] == "logs filter-log-events"


def test_a_soak_broken_off_by_a_refused_call_lists_what_it_did_not_reach(monkeypatch):
    subject = soak_lab()
    refuse_a_read(subject, "cloudformation", "refused-read")
    monkeypatch.setattr(GateStack, "parameters", lambda self: self._aws("cloudformation", "refused-read"))
    found = red(subject.soak("ecs_task_kill").summary())
    assert "injection 1 (ecs_task_kill) not_reached" in found and UNVERIFIED_WRITES in found


def test_a_case_is_not_lost_when_the_wait_after_it_is_refused(monkeypatch):
    def refused_wait(self):
        refuse("cloudwatch", "describe-alarms", "AccessDenied")()

    monkeypatch.setattr(SoakRunner, "_settle", refused_wait)
    summary = soak_lab().soak("ecs_task_kill").summary()
    assert summary["injections"][0]["case"]["recoverySeconds"] > 0
    assert "nobody knows whether the install came back to normal" in red(summary)
