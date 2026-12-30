"""The soak against an install in memory: what heals, what must be told, and what may never be lost."""

from __future__ import annotations

import json

import pytest

from tools.live_failure_lab import small_import  # noqa: F401
from tools.live_failure_soak_lab import soak_lab
from tools.live_failure_suite.injectors import InjectionGuardError
from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak import steady_load
from tools.live_failure_suite.soak.faults import FAULTS
from tools.live_failure_suite.soak.report import render_markdown



@pytest.fixture(autouse=True)
def quick_steady_imports(monkeypatch):
    monkeypatch.setattr(steady_load, "IMPORT_ROWS", 100)


def verdict(subject, *faults: str) -> dict:
    return json.loads(json.dumps(subject.soak(*faults).summary()))


def outcomes(summary: dict) -> list[str]:
    return [item["outcome"] for item in summary["injections"]]


def lab_for(fault_id: str):
    subject = soak_lab(FAULTS[fault_id].spec.required_stack_variant or StackVariant.STANDARD)
    # The usual fake server fails an interrupted import; the soak wants it finished.
    subject.service.interrupted_outcome = 2
    return subject


@pytest.mark.parametrize("fault_id", sorted(FAULTS))
def test_every_fault_is_proven_on_an_install_that_keeps_the_promise(fault_id):
    summary = verdict(lab_for(fault_id), fault_id)
    assert not summary["reasons"] and summary["overall"] == "incomplete"
    assert outcomes(summary) == [FAULTS[fault_id].outcome.value]
    assert summary["ledger"]["acknowledgedWrites"] > 0 and summary["load"]["importsReadBack"] > 0


@pytest.mark.parametrize("fault_id", sorted(name for name, fault in FAULTS.items() if fault.may_overlap))
def test_a_second_fault_joins_one_that_has_not_healed(fault_id):
    subject = lab_for(fault_id)
    summary = verdict(subject, f"{fault_id}+")
    assert outcomes(summary) == ["healed"], summary["reasons"]
    assert subject.aws.did("ecs", "stop-task") == 1


def test_the_summary_counts_and_spreads_the_recoveries():
    summary = verdict(soak_lab(), "ecs_task_kill", "whole_service_stop", "storage_nearly_full_alarm")
    assert not summary["reasons"] and summary["serverDigest"].startswith("sha256:")
    assert (summary["outcomes"]["healed"], summary["outcomes"]["escalated"]) == (2, 1)
    assert 0 < summary["recoverySeconds"]["mean"] <= summary["recoverySeconds"]["worst"]
    assert summary["toldSeconds"]["worst"] is not None
    assert "`whole_service_stop`" in render_markdown(summary)


def test_an_import_that_fails_cleanly_is_not_a_pass():
    subject = soak_lab()
    summary = verdict(subject, "worker_killed_mid_job")
    assert outcomes(summary) == ["failed"]
    assert "imports ended" in summary["injections"][0]["case"]["error"]


def test_a_database_nobody_starts_is_red_and_started_by_the_clean_up():
    subject = soak_lab()
    subject.aws.watchdog_acts = False
    summary = verdict(subject, "database_stopped")
    assert outcomes(summary) == ["failed"]
    assert subject.aws.did("rds", "start-db-instance") == 1


def test_an_alarm_told_only_by_its_own_name_is_red():
    subject = soak_lab()
    subject.aws.alarm_explanation = "Honua DatabaseStorage; see docs/aws-operations.md. Review x-ops-DatabaseStorage."
    summary = verdict(subject, "storage_nearly_full_alarm")
    assert outcomes(summary) == ["failed"]
    assert "must explain the cause" in summary["injections"][0]["case"]["error"]


def test_a_stopped_watchdog_nobody_was_told_about_is_red_and_started_again():
    subject = soak_lab()
    subject.aws._report_site_down = lambda: None
    summary = verdict(subject, "watchdog_stopped")
    assert outcomes(summary) == ["failed"]
    assert subject.world.parameters["QualificationFault"] != "WatchdogStopped"


@pytest.mark.parametrize(("setting", "expected"), [
    ("lose_record", "acknowledged writes are missing"), ("duplicate_record", "stored more than once")])
def test_a_write_lost_or_stored_twice_turns_the_soak_red(setting, expected):
    subject = soak_lab()
    setattr(subject.service, setting, "soak-run-1-1")
    summary = verdict(subject, "ecs_task_kill")
    assert outcomes(summary) == ["healed"] and summary["overall"] == "fail"
    assert expected in "; ".join(summary["reasons"])


def test_an_alarm_that_stays_on_fails_its_injection():
    subject = soak_lab()
    subject.world.time.after(380, lambda: subject.world.alarms.update(
        {name: "ALARM" for name in subject.world.alarms if name.endswith("DatabaseConnections")}))
    summary = verdict(subject, "ecs_task_kill")
    assert outcomes(summary) == ["failed"]
    assert "OpsAlarmDatabaseConnections" in "; ".join(summary["injections"][0]["problems"])


def test_an_install_that_never_heals_ends_the_soak_and_names_what_was_not_reached():
    subject = soak_lab()
    subject.world.recovers = False
    summary = verdict(subject, "ecs_task_kill", "whole_service_stop")
    assert outcomes(summary) == ["failed", "not_reached"]
    assert summary["overall"] == "fail"


def test_a_stack_of_another_run_is_refused_before_anything_is_broken():
    subject = soak_lab()
    subject.aws.attempt_tag = "someone-else"
    with pytest.raises(InjectionGuardError, match="HonuaGateAttempt"):
        subject.soak("ecs_task_kill")
    assert subject.aws.did("fis", "start-experiment") == 0


def test_an_install_without_the_qualification_template_is_refused():
    subject = soak_lab()
    del subject.world.parameters["QualificationFault"]
    with pytest.raises(InjectionGuardError, match="qualification template"):
        subject.soak("ecs_task_kill")
