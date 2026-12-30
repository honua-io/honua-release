"""A red reason is put down to the soak only when the record itself shows that the soak did it."""

from __future__ import annotations

import pytest

from tools.live_failure_lab import small_import  # noqa: F401
from tools.live_failure_soak_lab import soak_lab
from tools.live_failure_suite.evaluator import CAUSE_EVIDENCE_ASSERTION
from tools.live_failure_suite.models import (
    AssertionResult, CaseKind, CaseResult, Expectation, OutcomeStatus, StackVariant)
from tools.live_failure_suite.soak import steady_load
from tools.live_failure_suite.soak.attribution import OWN_ACTIONS_CHECK, Origin, origin_of_case, origin_of_problem
from tools.live_failure_suite.soak.report import NO_TIME_LEFT
from tools.live_failure_suite.soak.rig_evidence import RigEvidence

FIRST_CASE_ENDS = 316.0
NOTHING_REFUSED = RigEvidence([])


@pytest.fixture(autouse=True)
def quick_steady_imports(monkeypatch):
    monkeypatch.setattr(steady_load, "IMPORT_ROWS", 100)


def failed_case(*failed: str, **facts) -> CaseResult:
    assertions = tuple(AssertionResult(name, True, False, "x") for name in failed)
    return CaseResult("ecs_task_kill", CaseKind.FAILURE, Expectation.PASS, OutcomeStatus.UNEXPECTED_FAIL,
                      (AssertionResult("recovery_time", True, "recovery_time" not in failed, "x"), *assertions),
                      {"seconds": 180}, **{"recovery_seconds": 60.0, **facts})


def test_what_the_suite_changed_itself_is_the_soaks():
    assert origin_of_case(failed_case(OWN_ACTIONS_CHECK), (), NOTHING_REFUSED) is Origin.SOAK


@pytest.mark.parametrize("failed, problems", [
    (("ops_inbox_entry",), ()), (("told_in_plain_words",), ()), ((CAUSE_EVIDENCE_ASSERTION,), ()),
    ((OWN_ACTIONS_CHECK, "ops_inbox_entry"), ()), ((OWN_ACTIONS_CHECK, "recovery_time"), ()),
    ((OWN_ACTIONS_CHECK,), ("an alarm this fault does not explain: x",)), ((), ("the load stood still for 90 s",))])
def test_everything_else_a_case_finds_is_the_images(failed, problems):
    assert origin_of_case(failed_case(*failed), problems, NOTHING_REFUSED) is Origin.IMAGE


@pytest.mark.parametrize("facts", [{"recovery_seconds": None}, {"missing_assertions": ("rto",)}])
def test_a_case_that_measured_no_recovery_is_the_images(facts):
    assert origin_of_case(failed_case(OWN_ACTIONS_CHECK, **facts), (), NOTHING_REFUSED) is Origin.IMAGE


def test_what_was_not_reached_or_happened_outside_every_case_is_the_images():
    assert origin_of_case(None, (), NOTHING_REFUSED) is Origin.IMAGE
    assert origin_of_problem("ops-inbox entries appeared outside every case: x", NOTHING_REFUSED) is Origin.IMAGE


def assert_is_the_images(summary: dict) -> None:
    assert summary["reasons"] and not summary["soakReasons"] and not summary["rigReasons"], summary["soakReasons"]


def test_an_alarm_that_says_nobody_is_served_while_one_of_two_tasks_is_lost_is_the_images():
    subject = soak_lab(StackVariant.HIGH_AVAILABILITY)
    subject.world.time.after(200, subject.aws._report_site_down)
    summary = subject.soak("ecs_task_kill").summary()
    assert_is_the_images(summary)
    assert "OpsAlarmSiteDown" in "; ".join(summary["reasons"])


@pytest.mark.parametrize("at", [FIRST_CASE_ENDS - 100, FIRST_CASE_ENDS + 100])
def test_an_inbox_entry_nobody_expected_is_the_images_in_and_outside_a_case(at):
    subject = soak_lab()
    subject.world.time.after(at, lambda: subject.world.find("import-data-lost"))
    summary = subject.soak("ecs_task_kill").summary()
    assert_is_the_images(summary)
    assert "import-data-lost" in "; ".join(summary["reasons"])


def test_a_stopped_watchdog_explained_as_fine_is_the_images():
    subject = soak_lab()
    subject.aws.watchdog_explanation = "Everything is fine."
    assert_is_the_images(subject.soak("watchdog_stopped").summary())


def test_a_soak_that_runs_out_of_time_says_so_and_it_is_the_images():
    subject = soak_lab()
    subject.minutes = 60
    summary = subject.soak("ecs_task_kill", "whole_service_stop", "database_stopped").summary()
    unreached = [item["number"] for item in summary["injections"] if item["outcome"] == "not_reached"]
    assert unreached and f"{NO_TIME_LEFT} to start injection {unreached[0]}" in summary["reasons"]
    assert_is_the_images(summary)
