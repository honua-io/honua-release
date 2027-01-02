"""Whatever a soak finds makes it red, also what the suite itself did."""

from __future__ import annotations

import pytest

from tools.live_failure_lab import small_import  # noqa: F401
from tools.live_failure_soak_lab import soak_lab
from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak import steady_load
from tools.live_failure_suite.soak.procedures import DatabaseStopped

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
    assert not summary["rigReasons"]
    assert summary["injections"][0]["case"]["notes"]["changesBeforeRecovery"] == ["rds:start-db-instance"]
