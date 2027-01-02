"""Only what a refused call of the suite explains word for word is excusable, and nothing the server did ever is."""

from __future__ import annotations

import pytest

from tools.live_failure_lab import outage, refuse, small_import  # noqa: F401
from tools.live_failure_soak_lab import SoakLab, soak_lab
from tools.live_failure_suite.aws_calls import INSTALLER_UPDATE_SCRIPT, RefusedCall
from tools.live_failure_suite.case_session import CaseSession
from tools.live_failure_suite.gate_stack import GateStack
from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.procedures import RolledBackRelease, check
from tools.live_failure_suite.soak import steady_load
from tools.live_failure_suite.soak.faults import FAULTS
from tools.live_failure_suite.soak.plan import PlannedInjection, SoakPlan, SoakRequest
from tools.live_failure_suite.soak.procedures import DatabaseStopped, TasksStopped
from tools.live_failure_suite.soak.report import NO_TIME_LEFT, UNVERIFIED_WRITES, SoakRun
from tools.live_failure_suite.soak.rig_evidence import NO_LASTING_QUIET_KNOWN, RigEvidence
from tools.live_failure_suite.soak.runner import SoakRunner
from tools.live_failure_suite.soak.steady_load import SteadyLoad
from tools.test_live_failure_soak_combined import GOOD, attempt, excusing, verdict_on

FIRST_CASE_ENDS = 316.0


@pytest.fixture(autouse=True)
def quick_steady_imports(monkeypatch):
    monkeypatch.setattr(steady_load, "IMPORT_ROWS", 100)


def refuse_a_read(subject: SoakLab, *operation: str) -> None:
    subject.aws.overrides[operation] = refuse(*operation, "AccessDenied")


def product_reasons(subject: SoakLab, fault: str = "ecs_task_kill") -> str:
    summary = subject.soak(fault).summary()
    assert summary["overall"] == "fail" and summary["refusedCalls"]
    return "; ".join(reason for reason in summary["reasons"] if reason not in summary["rigReasons"])


def refuse_evidence(subject: SoakLab) -> None:
    """The case goes on without this answer."""
    subject.issue_state = "closed"
    refuse_a_read(subject, "logs", "filter-log-events")


REFUSAL = "AWS refused the suite's own role x:Y on z"
ERROR = "AwsCommandError: aws x y failed (AccessDenied)"
EVIDENCE = RigEvidence([RefusedCall("x y", "AccessDenied", "t", REFUSAL, ERROR)])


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
    not_reached = PlannedInjection(1, FAULTS["ecs_task_kill"], 0, False)
    plan = SoakPlan(SoakRequest(1, 120, StackVariant.STANDARD), (not_reached,))
    broken_off = SoakRun(plan, problems=[ERROR], refused_calls=list(EVIDENCE.calls))
    assert UNVERIFIED_WRITES in broken_off.rig_reasons and ERROR in broken_off.rig_reasons
    broken_off.load = {"attempts": 9}
    assert UNVERIFIED_WRITES not in broken_off.rig_reasons and ERROR in broken_off.rig_reasons


def test_what_the_time_ran_out_for_is_not_put_down_to_a_refused_call():
    injection = PlannedInjection(1, FAULTS["ecs_task_kill"], 0, False)
    plan = SoakPlan(SoakRequest(1, 120, StackVariant.STANDARD), (injection,))
    refused = list(EVIDENCE.calls)
    broken_off = SoakRun(plan, problems=[ERROR], refused_calls=refused)
    assert "injection 1 (ecs_task_kill) not_reached" in broken_off.rig_reasons
    out_of_time = SoakRun(plan, problems=[ERROR, f"{NO_TIME_LEFT} to start injection 1"], refused_calls=refused)
    assert f"{NO_TIME_LEFT} to start injection 1" not in out_of_time.rig_reasons


def test_a_refused_call_in_the_wait_after_a_case_explains_nothing_and_what_was_seen_there_is_kept(monkeypatch):
    shortfalls = SteadyLoad.shortfalls
    subject = soak_lab()
    refuse_a_read(subject, "cloudwatch", "refused-read")

    def fail_then_refuse(self):
        if "requests failed" in "".join(seen := shortfalls(self)):
            subject.world.time.after(20, lambda: monkeypatch.setattr(GateStack, "active_alarms", refused_alarms))
        return seen

    def refused_alarms(self):
        return self._aws("cloudwatch", "refused-read")

    monkeypatch.setattr(SteadyLoad, "shortfalls", fail_then_refuse)
    outage(subject, FIRST_CASE_ENDS + 5, 200)
    seen = product_reasons(subject)
    assert "nobody knows whether the install came back to normal" in seen and "requests failed" in seen


def refuse_at_the_end(subject: SoakLab, monkeypatch) -> None:
    """The case has seen everything by then, but has reported none of it."""
    settle = CaseSession.settle_inbox

    def settle_then_ask(self, quiet_seconds):
        settle(self, quiet_seconds)
        self.harness.aws("rds", "refused-read")

    refuse_a_read(subject, "rds", "refused-read")
    monkeypatch.setattr(CaseSession, "settle_inbox", settle_then_ask)


def report_lost_data(subject: SoakLab) -> None:
    subject.world.time.after(FIRST_CASE_ENDS - 100, lambda: subject.world.find("import-data-lost"))


def recover_late(subject: SoakLab) -> None:
    subject.world.recovers = False
    subject.world.time.after(500, subject.world.start_task)


def fail_writes_after_the_recovery(subject: SoakLab) -> None:
    outage(subject, 150, 60)


def explain_nothing(subject: SoakLab) -> None:
    subject.aws.alarm_explanation = "Everything is fine."


@pytest.mark.parametrize("fault, misbehave, finding", [
    ("ecs_task_kill", report_lost_data, "import-data-lost"),
    ("worker_killed_mid_job", lambda _subject: None, "the imports ended"),
    ("ecs_task_kill", recover_late, "RTO exceeded"),
    ("ecs_task_kill", fail_writes_after_the_recovery, "writes failed"),
    ("storage_nearly_full_alarm", explain_nothing, "must explain the cause")])
def test_a_refused_call_at_the_end_of_a_case_hides_nothing_the_case_had_seen(monkeypatch, fault, misbehave, finding):
    whole = soak_lab()
    misbehave(whole)
    assert finding in "; ".join(whole.soak(fault).summary()["reasons"])
    cut_short = soak_lab()
    misbehave(cut_short)
    refuse_at_the_end(cut_short, monkeypatch)
    summary = cut_short.soak(fault).summary()
    assert summary["refusedCalls"] and finding in summary["reasons"][0], summary["reasons"]
    assert summary["reasons"][0] not in summary["rigReasons"]
    assert verdict_after_a_good_repeat(summary) == "fail"


def verdict_after_a_good_repeat(summary: dict) -> str:
    red = attempt(1, 10, **{key: summary[key] for key in ("overall", "exitCode", "reasons", "rigReasons", "refusedCalls")})
    return verdict_on(red, *GOOD, **excusing("1001-1"))["overall"]


def test_a_refused_call_after_the_fault_excuses_nothing_even_of_a_case_that_healed(monkeypatch):
    subject = soak_lab()
    refuse_at_the_end(subject, monkeypatch)
    summary = subject.soak("database_stopped").summary()
    assert summary["injections"][0]["case"]["recoverySeconds"] > 0 and not summary["rigReasons"]
    assert verdict_after_a_good_repeat(summary) == "fail"


def test_a_case_that_never_recovered_before_the_refused_call_says_so(monkeypatch):
    subject = soak_lab()
    refuse_a_read(subject, "rds", "refused-read")
    monkeypatch.setattr(CaseSession, "wait_for_recovery", lambda self, *_: self.harness.aws("rds", "refused-read"))
    assert "no recovery was measured in the" in product_reasons(subject)


@pytest.mark.parametrize("fault, operation", [
    ("whole_service_stop", ("ecs", "stop-task")), ("database_stopped", ("rds", "stop-db-instance")),
    ("storage_nearly_full_alarm", ("cloudwatch", "set-alarm-state")),
    ("ecs_task_kill", ("fis", "start-experiment")),
    ("crash_at_start", ("cloudformation", "execute-change-set"))])
def test_a_fault_that_aws_refused_to_start_put_nothing_under_test(fault, operation):
    subject = soak_lab()
    refuse_a_read(subject, *operation)
    summary = subject.soak(fault).summary()
    assert summary["reasons"] == summary["rigReasons"] != [], summary["reasons"]
    assert verdict_after_a_good_repeat(summary) == "pass"


@pytest.mark.parametrize("operation", [
    ("cloudwatch", "describe-alarms"), ("rds", "describe-db-instances"), ("elbv2", "describe-target-health")])
@pytest.mark.parametrize("running, verdict", [(0, "fail"), (1, "pass")])
def test_an_install_found_unhealthy_just_before_a_fault_stays_a_finding(monkeypatch, operation, running, verdict):
    """Both the lost task and the refusal are over a moment later, so only this one look can tell."""
    subject = soak_lab()
    prepare = DatabaseStopped.prepare

    def refuse_once(*_):
        subject.aws.overrides.clear()
        refuse(*operation, "AccessDenied")()

    def prepare_then_lose_a_task(self):
        prepare(self)
        [service] = subject.aws("ecs", "describe-services")["services"]
        subject.aws.overrides["ecs", "describe-services"] = lambda *_: {
            "services": [{**service, "runningCount": running}]}
        subject.aws.overrides[operation] = refuse_once

    monkeypatch.setattr(DatabaseStopped, "prepare", prepare_then_lose_a_task)
    summary = subject.soak("database_stopped").summary()
    assert summary["refusedCalls"] and ("service runs 0 of 1 tasks" in summary["reasons"][0]) is (verdict == "fail")
    assert verdict_after_a_good_repeat(summary) == verdict


def test_a_start_refused_after_its_first_answer_was_lost_may_have_started_the_fault():
    subject = soak_lab()
    refused = refuse("fis", "start-experiment", "AccessDenied")

    def lose_the_answer(*_):
        subject.aws.overrides["fis", "start-experiment"] = refused
        raise TimeoutError("no answer")

    subject.aws.overrides["fis", "start-experiment"] = lose_the_answer
    assert "the answer to an earlier start was lost" in product_reasons(subject)


def test_a_start_that_ended_in_no_answer_may_have_started_the_fault(monkeypatch):
    started = []
    start = CaseSession.start_fault

    def start_then_note(self, change):
        try:
            start(self, change)
        finally:
            started.append(self.fault)

    monkeypatch.setattr(CaseSession, "start_fault", start_then_note)
    subject = soak_lab()

    def no_answer(*_):
        raise TimeoutError("no answer")

    subject.aws.overrides["rds", "stop-db-instance"] = no_answer
    subject.soak("database_stopped")
    assert started and started[0] is not None


def test_a_telling_time_is_kept_when_a_refused_call_ends_the_case(monkeypatch):
    subject = soak_lab()
    refuse_at_the_end(subject, monkeypatch)
    [injection] = subject.soak("storage_nearly_full_alarm").summary()["injections"]
    assert injection["case"]["recoveryClock"]["judgedFrom"] == "the fault, until the ops inbox told a person"


def test_a_refused_call_of_a_run_whose_every_fault_had_started_explains_nothing(monkeypatch):
    subject = soak_lab()
    refuse_a_read(subject, "logs", "refused-read")
    monkeypatch.setattr(SoakRunner, "_sweep", lambda self: self._harness.aws("logs", "refused-read"))
    summary = subject.soak("ecs_task_kill").summary()
    assert summary["refusedCalls"] and ERROR.replace("x y", "logs refused-read") in summary["reasons"]
    assert not summary["rigReasons"]


def test_a_refused_check_of_the_first_fault_leaves_the_one_of_the_second(monkeypatch):
    subject = soak_lab()
    refuse_a_read(subject, "rds", "refused-read")
    monkeypatch.setattr(RolledBackRelease, "checks", lambda self: self.harness.aws("rds", "refused-read"))
    monkeypatch.setattr(TasksStopped, "checks", lambda _self: {"desired_count_restored": check(False, "one task is missing")})
    assert "one task is missing" in product_reasons(subject, "bad_config_push+")


@pytest.mark.parametrize("policy", ["no resource-based policy allows it", "deny in a VPC endpoint policy"])
def test_a_refusal_by_a_policy_the_install_brought_is_not_the_suites(policy):
    of_install = RigEvidence([RefusedCall("x y", "AccessDenied", "t", REFUSAL, f"{ERROR}: {policy}")])
    assert not of_install.calls and EVIDENCE.calls


def test_help_of_the_suite_before_the_refused_call_stays_on_record(monkeypatch):
    confirm = DatabaseStopped.confirm_fault

    def confirm_and_help(self):
        confirm(self)
        self.harness.aws("rds", "start-db-instance", "--db-instance-identifier", self._database)

    monkeypatch.setattr(DatabaseStopped, "confirm_fault", confirm_and_help)
    subject = soak_lab()
    subject.aws.watchdog_acts = False
    refuse_at_the_end(subject, monkeypatch)
    summary = subject.soak("database_stopped").summary()
    assert "operator action detected: 1" in summary["reasons"][0] and not summary["rigReasons"]
    assert "rds:start-db-instance" in str(summary["injections"][0]["case"]["notes"]["changesBeforeRecovery"])


def test_a_run_nothing_was_refused_puts_nothing_down_to_the_rig():
    subject = soak_lab()
    subject.world.recovers = False
    summary = subject.soak("ecs_task_kill", "whole_service_stop").summary()
    assert summary["reasons"] and not summary["rigReasons"] and not summary["refusedCalls"]

