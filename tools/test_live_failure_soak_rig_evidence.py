"""Only what a refused AWS call explains word for word may be put down to the rig."""

from __future__ import annotations

import pytest

from tools.live_failure_lab import refuse, small_import  # noqa: F401
from tools.live_failure_soak_lab import SoakLab, soak_lab
from tools.live_failure_suite.aws_calls import RefusedCall
from tools.live_failure_suite.gate_stack import GateStack
from tools.live_failure_suite.models import CaseKind, CaseResult, Expectation, OutcomeStatus, StackVariant
from tools.live_failure_suite.phase_times import RECOVERING
from tools.live_failure_suite.soak import steady_load
from tools.live_failure_suite.soak.attribution import Origin
from tools.live_failure_suite.soak.faults import FAULTS
from tools.live_failure_suite.soak.plan import PlannedInjection, SoakPlan, SoakRequest
from tools.live_failure_suite.soak.report import NO_TIME_LEFT, UNVERIFIED_WRITES, SoakRun
from tools.live_failure_suite.soak.rig_evidence import RigEvidence
from tools.live_failure_suite.soak.runner import SoakRunner

FIRST_CASE_ENDS = 316.0


@pytest.fixture(autouse=True)
def quick_steady_imports(monkeypatch):
    monkeypatch.setattr(steady_load, "IMPORT_ROWS", 100)


def refuse_a_read(subject: SoakLab, *operation: str) -> None:
    subject.aws.overrides[operation] = refuse(*operation, "AccessDenied")


def product_reasons(subject: SoakLab) -> str:
    summary = subject.soak("ecs_task_kill").summary()
    assert summary["overall"] == "fail" and summary["refusedCalls"]
    return "; ".join(reason for reason in summary["reasons"] if reason not in summary["rigReasons"])


def refuse_evidence(subject: SoakLab) -> None:
    """The case goes on without this answer."""
    subject.issue_state = "closed"
    refuse_a_read(subject, "logs", "filter-log-events")


def test_a_healed_case_that_lacks_only_a_refused_answer_is_the_rigs():
    subject = soak_lab()
    refuse_evidence(subject)
    subject.world.time.after(FIRST_CASE_ENDS + 30, subject.aws.overrides.clear)
    summary = subject.soak("ecs_task_kill").summary()
    assert summary["reasons"] == summary["rigReasons"] != []
    call = summary["refusedCalls"][0]
    assert call["code"] == "AccessDenied" and call["at"] and call["called"] == "logs filter-log-events"


REFUSAL = "AWS refused the suite's own role x:Y on z"
ERROR = "AwsCommandError: aws x y failed (AccessDenied)"
EVIDENCE = RigEvidence([RefusedCall("x y", "AccessDenied", "t", REFUSAL, ERROR)])


@pytest.mark.parametrize("error, waited, missing, is_explained", [
    (f"{REFUSAL}; {ERROR}", 100, ("rto",), True),
    (f"{REFUSAL}; {ERROR}", 200, ("rto",), False),
    (REFUSAL, 200, (), True),
    (REFUSAL, 100, ("rto",), False),
    (f"{REFUSAL}; RTO exceeded", 100, (), False),
    ("", 100, (), False)])
def test_a_case_is_explained_only_by_the_words_of_the_refusal(error, waited, missing, is_explained):
    result = CaseResult(
        "ecs_task_kill", CaseKind.FAILURE, Expectation.PASS, OutcomeStatus.RIG_FAULT, (), {"seconds": 180},
        missing_assertions=missing, error=error, phases=({"phase": RECOVERING, "seconds": waited},))
    assert EVIDENCE.explains_case(result) is is_explained


def test_a_check_that_was_refused_at_the_end_is_not_put_down_to_the_rig():
    subject = soak_lab()
    subject.issue_state = "closed"
    refuse_a_read(subject, "logs", "filter-log-events")
    assert "log could not be searched" in product_reasons(subject)


def test_only_an_error_and_no_mere_refusal_breaks_a_run_off():
    assert EVIDENCE.ended(["something else", ERROR]) and not EVIDENCE.ended([REFUSAL])


def test_a_run_broken_off_by_a_refused_call_puts_what_it_did_not_reach_down_to_the_rig(monkeypatch):
    subject = soak_lab()
    refuse_a_read(subject, "cloudformation", "refused-read")
    monkeypatch.setattr(GateStack, "parameters", lambda self: self._aws("cloudformation", "refused-read"))
    summary = subject.soak("ecs_task_kill").summary()
    assert summary["injections"][0]["outcome"] == "not_reached"
    assert len(summary["reasons"]) >= 3 and summary["reasons"] == summary["rigReasons"]


def test_a_recovery_past_its_limit_stays_the_products():
    subject = soak_lab()
    refuse_evidence(subject)
    subject.world.recovers = False
    subject.world.time.after(500, subject.world.start_task)
    assert "RTO exceeded" in product_reasons(subject)


def test_an_inbox_entry_outside_every_case_stays_the_products():
    subject = soak_lab()
    refuse_evidence(subject)
    subject.world.time.after(FIRST_CASE_ENDS + 100, lambda: subject.world.find("licence-expired"))
    assert "licence-expired" in product_reasons(subject)


def test_lost_work_stays_the_products():
    subject = soak_lab()
    refuse_evidence(subject)
    subject.service.lose_record = "soak-run-1-1"
    assert "acknowledged writes are missing" in product_reasons(subject)


def test_an_install_that_does_not_come_back_to_normal_stays_the_products():
    subject = soak_lab()
    refuse_evidence(subject)
    subject.world.time.after(380, lambda: subject.world.alarms.update(
        {name: "ALARM" for name in subject.world.alarms if name.endswith("DatabaseConnections")}))
    assert "rig_fault" in product_reasons(subject)


def test_writes_that_a_load_sent_and_nobody_verified_stay_the_products():
    plan = SoakPlan(SoakRequest(1, 120, StackVariant.STANDARD), ())
    broken_off = SoakRun(plan, problems=[ERROR], refused_calls=list(EVIDENCE.calls))
    assert broken_off.reasons_of(Origin.RIG) == [UNVERIFIED_WRITES, ERROR]
    broken_off.load = {"attempts": 9}
    assert broken_off.reasons_of(Origin.RIG) == [ERROR]


def test_what_the_time_ran_out_for_is_not_put_down_to_a_refused_call():
    injection = PlannedInjection(1, FAULTS["ecs_task_kill"], 0, False)
    plan = SoakPlan(SoakRequest(1, 120, StackVariant.STANDARD), (injection,))
    refused = list(EVIDENCE.calls)
    broken_off = SoakRun(plan, problems=[ERROR], refused_calls=refused)
    assert "injection 1 (ecs_task_kill) not_reached" in broken_off.reasons_of(Origin.RIG)
    out_of_time = SoakRun(plan, problems=[ERROR, f"{NO_TIME_LEFT} to start injection 1"], refused_calls=refused)
    assert out_of_time.reasons_of(Origin.RIG) == [ERROR]


def test_a_case_is_not_lost_when_the_wait_after_it_is_refused(monkeypatch):
    def refused_wait(self):
        refuse("cloudwatch", "describe-alarms", "AccessDenied")()

    monkeypatch.setattr(SoakRunner, "_settle", refused_wait)
    summary = soak_lab().soak("ecs_task_kill").summary()
    assert summary["injections"][0]["case"]["recoverySeconds"] > 0 and not summary["rigReasons"]
    assert "nobody knows whether the install came back to normal" in "; ".join(summary["reasons"])


def test_a_run_nothing_was_refused_puts_nothing_down_to_the_rig():
    subject = soak_lab()
    subject.world.recovers = False
    summary = subject.soak("ecs_task_kill", "whole_service_stop").summary()
    assert summary["reasons"] and not summary["rigReasons"] and not summary["refusedCalls"]

