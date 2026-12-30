"""Only what a refused call of the suite explains word for word is excusable, and nothing the server did ever is."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tools.live_failure_lab import refuse, small_import  # noqa: F401
from tools.live_failure_soak_lab import SoakLab, soak_lab
from tools.live_failure_suite.aws_calls import INSTALLER_UPDATE_SCRIPT, RefusedCall
from tools.live_failure_suite.case_session import CaseSession
from tools.live_failure_suite.gate_stack import GateStack
from tools.live_failure_suite.models import CaseKind, CaseResult, Expectation, OutcomeStatus, StackVariant
from tools.live_failure_suite.phase_times import RECOVERING
from tools.live_failure_suite.soak import steady_load
from tools.live_failure_suite.soak.faults import FAULTS
from tools.live_failure_suite.soak.plan import PlannedInjection, SoakPlan, SoakRequest
from tools.live_failure_suite.soak.procedures import DatabaseStopped
from tools.live_failure_suite.soak.report import NO_TIME_LEFT, UNVERIFIED_WRITES, SoakRun
from tools.live_failure_suite.soak.rig_evidence import NO_LASTING_QUIET_KNOWN, RigEvidence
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
    assert EVIDENCE.explains_case(result, ()) is is_explained
    assert not EVIDENCE.explains_case(result, ("the load stood still for 90 s",))


def test_a_check_that_was_refused_at_the_end_is_not_put_down_to_the_rig():
    subject = soak_lab()
    subject.issue_state = "closed"
    refuse_a_read(subject, "logs", "filter-log-events")
    assert "log could not be searched" in product_reasons(subject)


def test_a_reason_without_words_of_a_refusal_is_not_explained():
    assert not EVIDENCE.explains("") and not EVIDENCE.explains(NO_LASTING_QUIET_KNOWN)
    assert EVIDENCE.explains(NO_LASTING_QUIET_KNOWN + ERROR)
    ended_otherwise = SoakRun(SoakPlan(SoakRequest(1, 120, StackVariant.STANDARD), ()), problems=["something else"])
    assert UNVERIFIED_WRITES in ended_otherwise.reasons and not ended_otherwise.rig_reasons


def test_a_refused_script_of_the_installer_is_no_call_of_the_suite():
    of_script = RigEvidence([RefusedCall(INSTALLER_UPDATE_SCRIPT, "AccessDenied", "t", REFUSAL, ERROR)])
    assert not of_script.explains(ERROR) and not of_script.ended([ERROR]) and EVIDENCE.explains(ERROR)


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
    assert broken_off.rig_reasons == [UNVERIFIED_WRITES, ERROR]
    broken_off.load = {"attempts": 9}
    assert broken_off.rig_reasons == [ERROR]


def test_what_the_time_ran_out_for_is_not_put_down_to_a_refused_call():
    injection = PlannedInjection(1, FAULTS["ecs_task_kill"], 0, False)
    plan = SoakPlan(SoakRequest(1, 120, StackVariant.STANDARD), (injection,))
    refused = list(EVIDENCE.calls)
    broken_off = SoakRun(plan, problems=[ERROR], refused_calls=refused)
    assert "injection 1 (ecs_task_kill) not_reached" in broken_off.rig_reasons
    out_of_time = SoakRun(plan, problems=[ERROR, f"{NO_TIME_LEFT} to start injection 1"], refused_calls=refused)
    assert f"{NO_TIME_LEFT} to start injection 1" not in out_of_time.rig_reasons


def test_a_refused_call_in_the_wait_after_a_healed_case_explains_that_wait(monkeypatch):
    settle = SoakRunner._settle

    def refused_wait(self):
        self._harness.aws("cloudwatch", "refused-read")
        return settle(self)

    monkeypatch.setattr(SoakRunner, "_settle", refused_wait)
    subject = soak_lab()
    refuse_a_read(subject, "cloudwatch", "refused-read")
    summary = subject.soak("ecs_task_kill").summary()
    assert summary["injections"][0]["case"]["recoverySeconds"] > 0
    assert summary["overall"] == "fail" and summary["reasons"] == summary["rigReasons"] != []
    assert "nobody knows whether the install came back to normal" in summary["reasons"][0]


def broken_off_after_its_recovery(subject: SoakLab, monkeypatch) -> dict:
    """The database heals, and the last check of the case then meets a refused call."""
    refuse_a_read(subject, "rds", "refused-read")
    monkeypatch.setattr(DatabaseStopped, "checks", lambda self: self.harness.aws("rds", "refused-read"))
    summary = subject.soak("database_stopped").summary()
    assert summary["overall"] == "fail" and summary["injections"][0]["outcome"] == "rig_fault"
    return summary


def test_a_case_broken_off_after_its_recovery_is_explained_when_nothing_was_red_before(monkeypatch):
    summary = broken_off_after_its_recovery(soak_lab(), monkeypatch)
    assert summary["reasons"] == summary["rigReasons"], summary["reasons"]


def test_help_of_the_suite_before_the_refused_call_stays_the_products(monkeypatch):
    confirm = DatabaseStopped.confirm_fault

    def confirm_and_help(self):
        confirm(self)
        self.harness.aws("rds", "start-db-instance", "--db-instance-identifier", self._database)

    monkeypatch.setattr(DatabaseStopped, "confirm_fault", confirm_and_help)
    subject = soak_lab()
    subject.aws.watchdog_acts = False
    summary = broken_off_after_its_recovery(subject, monkeypatch)
    assert "rds:start-db-instance" in summary["reasons"][0] and summary["reasons"][0] not in summary["rigReasons"]


def test_a_probe_write_lost_before_the_refused_call_stays_the_products(monkeypatch):
    verify = CaseSession.verify_probe
    monkeypatch.setattr(CaseSession, "verify_probe", lambda self: replace(verify(self), observed_checksum="other"))
    summary = broken_off_after_its_recovery(soak_lab(), monkeypatch)
    assert "was read back" in summary["reasons"][0] and summary["reasons"][0] not in summary["rigReasons"]


def test_a_run_nothing_was_refused_puts_nothing_down_to_the_rig():
    subject = soak_lab()
    subject.world.recovers = False
    summary = subject.soak("ecs_task_kill", "whole_service_stop").summary()
    assert summary["reasons"] and not summary["rigReasons"] and not summary["refusedCalls"]

