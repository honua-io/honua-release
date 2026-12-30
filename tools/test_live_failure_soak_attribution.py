"""A red reason is put down to the soak only when another list or wording in this repository could turn it green."""

from __future__ import annotations

import pytest

from tools.live_failure_lab import small_import  # noqa: F401
from tools.live_failure_soak_lab import soak_lab
from tools.live_failure_suite.evaluator import CAUSE_EVIDENCE_ASSERTION
from tools.live_failure_suite.models import AssertionResult, CaseKind, CaseResult, Expectation, OutcomeStatus
from tools.live_failure_suite.soak import steady_load
from tools.live_failure_suite.soak.attribution import (
    INBOX_ENTRIES, LOAD_STOOD_STILL, NO_TIME_LEFT, UNEXPLAINED_ALARM, Origin, origin_of_case, origin_of_problem)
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


@pytest.mark.parametrize("failed, problems, origin", [
    (("ops_inbox_entry",), (), Origin.SOAK),
    (("told_in_plain_words", "no_operator_action", CAUSE_EVIDENCE_ASSERTION), (), Origin.SOAK),
    ((), (f"{UNEXPLAINED_ALARM}x",), Origin.SOAK),
    ((), (f"{LOAD_STOOD_STILL} for 90 s",), Origin.SOAK),
    (("ops_inbox_entry", "data_integrity_probe"), (), Origin.IMAGE),
    (("recovery_time",), (), Origin.IMAGE),
    (("ops_inbox_entry",), ("not back to normal",), Origin.IMAGE)])
def test_only_what_the_soak_judges_by_its_own_lists_is_the_soaks(failed, problems, origin):
    assert origin_of_case(failed_case(*failed), problems, NOTHING_REFUSED) is origin


@pytest.mark.parametrize("facts", [{"recovery_seconds": None}, {"missing_assertions": ("rto",)}])
def test_a_case_that_measured_no_recovery_is_the_images(facts):
    assert origin_of_case(failed_case("ops_inbox_entry", **facts), (), NOTHING_REFUSED) is Origin.IMAGE


@pytest.mark.parametrize("text, origin", [
    (f"{INBOX_ENTRIES}appeared outside every case: x", Origin.SOAK), (f"{NO_TIME_LEFT} to start", Origin.SOAK),
    ("StepTimeout: the install did not heal", Origin.IMAGE)])
def test_a_problem_outside_every_case_nobody_can_tell_is_the_images(text, origin):
    assert origin_of_problem(text, NOTHING_REFUSED) is origin


def test_an_inbox_entry_outside_every_case_is_put_down_to_the_soak():
    subject = soak_lab()
    subject.world.time.after(FIRST_CASE_ENDS + 100, lambda: subject.world.find("licence-expired"))
    summary = subject.soak("ecs_task_kill").summary()
    assert summary["reasons"] == summary["soakReasons"] and "licence-expired" in summary["soakReasons"][0]


def test_a_soak_that_runs_out_of_time_says_so_and_puts_it_down_to_itself():
    subject = soak_lab()
    subject.minutes = 60
    summary = subject.soak("ecs_task_kill", "whole_service_stop", "database_stopped").summary()
    unreached = [item["number"] for item in summary["injections"] if item["outcome"] == "not_reached"]
    assert unreached and f"{NO_TIME_LEFT} to start injection {unreached[0]}" in summary["reasons"]
    assert set(summary["reasons"]) == set(summary["soakReasons"]) and not summary["rigReasons"]
