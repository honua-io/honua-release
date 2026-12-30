"""Each promise a soak checks, broken by an install in memory: the check that notices it is the reason given."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from tools import live_failure_fakes
from tools.live_failure_lab import small_import  # noqa: F401
from tools.live_failure_soak_lab import RUN_TOKEN, SoakLab, soak_lab
from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak import load_lane, steady_load
from tools.live_failure_suite.soak.faults import CONNECTIONS_HIGH, FAULTS, STORAGE_LOW, WATCHDOG_SILENT
from tools.live_failure_suite.soak.load_tally import LoadKind, LoadTally
from tools.live_failure_suite.soak.procedures import TasksStopped
from tools.live_failure_suite.soak.telling import AlarmHeld
from tools.live_failure_suite.waiting import Clock

# The first injection comes 26 s after the start of the run, and its case ends 290 s later.
DURING_FIRST_CASE = 60.0
# The install answers again, and the case still watches its inbox.
AFTER_RECOVERY = 120.0
INSTALLERS_SITE_DOWN_TEXT = (
    "Site outage corroborated by public and origin or edge checks (or regional target health and server "
    "database-backed heartbeat outside us-east-1), or loss of the independent watchdog heartbeat.")


@pytest.fixture(autouse=True)
def quick_steady_imports(monkeypatch):
    monkeypatch.setattr(steady_load, "IMPORT_ROWS", 100)


def reasons(subject: SoakLab, *faults: str) -> str:
    summary = subject.soak(*faults).summary()
    assert summary["overall"] == "fail"
    return "; ".join(summary["reasons"])


def after(subject: SoakLab, seconds: float, event) -> None:
    subject.world.time.after(seconds, event)


def hang_load(subject: SoakLab, seconds: float) -> None:
    """Neither lane of the load gets to run for this long."""
    listeners = subject.world.time._listeners
    held = list(listeners)
    listeners.clear()
    after(subject, seconds, lambda: listeners.extend(held))


def test_a_recovery_past_its_limit():
    subject = soak_lab()
    subject.world.recovers = False
    after(subject, 500, subject.world.start_task)
    assert "RTO exceeded" in reasons(subject, "ecs_task_kill")


def test_an_inbox_entry_nobody_can_explain():
    subject = soak_lab()
    after(subject, DURING_FIRST_CASE, lambda: subject.world.find("licence-expired"))
    assert "unexpected ops-inbox entries: licence-expired" in reasons(subject, "ecs_task_kill")


@pytest.mark.parametrize("fault_id", ["ecs_task_kill", "connections_nearly_exhausted_alarm"])
def test_an_alarm_of_another_fault(fault_id):
    subject = soak_lab()
    after(subject, AFTER_RECOVERY, lambda: subject.world.raise_alarm("OpsAlarmDatabaseStorage"))
    after(subject, AFTER_RECOVERY + 30, subject.world.clear_alarms)
    assert "does not explain: Alarm OpsAlarmDatabaseStorage is active" in reasons(subject, fault_id)


def test_a_run_that_helps_the_install_recover(monkeypatch):
    plain = TasksStopped.restored

    def restored_with_help(self) -> bool:
        AlarmHeld._set_state(self, "OK")
        return plain(self)

    monkeypatch.setattr(TasksStopped, "alarm", "OpsAlarmDatabaseStorage", raising=False)
    monkeypatch.setattr(TasksStopped, "restored", restored_with_help)
    assert "operator action detected" in reasons(soak_lab(), "whole_service_stop")


def test_requests_that_go_on_failing_now_and_then():
    subject = soak_lab()
    subject.service.fail_every_nth_edit = 4
    found = reasons(subject, "ecs_task_kill")
    assert "requests failed" in found and "succeeded" not in found


def test_a_load_that_hangs_for_good_is_not_a_quiet_one():
    subject = soak_lab()
    after(subject, DURING_FIRST_CASE, lambda: hang_load(subject, 1e6))
    assert "only 0 of at least 30 reads succeeded" in reasons(subject, "ecs_task_kill")


def test_an_upload_without_an_answer_holds_up_no_request(monkeypatch):
    monkeypatch.setattr(load_lane, "STEP_SECONDS", 0.001)
    answer, went_on = threading.Event(), threading.Event()
    steps = []

    def send_request() -> None:
        steps.append(1)
        if len(steps) == 5:
            went_on.set()

    uploading, requesting = load_lane.LoadLane(Clock(), answer.wait), load_lane.LoadLane(Clock(), send_request)
    uploading.start()
    requesting.start()
    try:
        assert went_on.wait(10)
    finally:
        answer.set()
        uploading.stop()
        requesting.stop()


def test_a_load_that_stood_still_during_the_fault():
    subject = soak_lab()
    after(subject, DURING_FIRST_CASE, lambda: hang_load(subject, 100))
    assert "the load stood still" in reasons(subject, "ecs_task_kill")


def test_imports_that_never_end():
    subject = soak_lab()
    after(subject, DURING_FIRST_CASE, lambda: setattr(subject.service, "rows_per_second", 1e-6))
    assert "only 0 of at least 1 imports succeeded" in reasons(subject, "ecs_task_kill")


def test_an_import_of_the_load_that_ends_failed():
    subject = soak_lab()
    subject.service.fail_small_imports = True
    assert "ended Failed" in reasons(subject, "ecs_task_kill")


def test_a_service_left_with_fewer_tasks_than_it_wants():
    stack = SimpleNamespace(service=lambda: {"runningCount": 1, "desiredCount": 2})
    stopped = TasksStopped(SimpleNamespace(stack=stack), None, None)
    assert not stopped.checks()["desired_count_restored"]["passed"]


@pytest.mark.parametrize(("setting", "value", "rows"), [("lost_rows", 1, 99), ("alter_rows", True, 100)])
def test_a_completed_import_whose_rows_are_lost_or_altered(setting, value, rows):
    subject = soak_lab()
    setattr(subject.service, setting, value)
    assert f"its {rows} stored rows are not the 100 rows that were sent" in reasons(subject, "ecs_task_kill")


def test_a_record_that_holds_a_value_nobody_sent():
    subject = soak_lab()
    subject.service.alter_record = f"soak-{RUN_TOKEN}-1"
    assert "hold a value nobody was told is stored" in reasons(subject, "ecs_task_kill")


def test_a_probe_write_that_is_acknowledged_and_lost():
    subject = soak_lab()
    subject.service.lose_writes_after = DURING_FIRST_CASE
    found = reasons(subject, "ecs_task_kill")
    assert "acknowledged writes are missing" in found and "injection 1 (ecs_task_kill) failed" in found


def test_a_first_fault_that_healed_before_the_second_counts_for_nothing():
    subject = soak_lab()
    subject.aws.stop_task_seconds = 300
    summary = subject.soak("bad_config_push+").summary()
    assert summary["outcomes"]["not_overlapping"] == 1 and not summary["reasons"]
    assert summary["overall"] == "incomplete"
    assert "bad_config_push" in summary["missingProof"][0] and "0 of at least" in summary["missingProof"][1]
    note = summary["injections"][0]["case"]["notes"]["secondFault"]
    assert note["firstStillFeltAtSeconds"] is None and note["secondsSinceFirst"] >= 300


def test_a_failover_that_ended_before_the_second_fault_counts_for_nothing():
    subject = soak_lab(StackVariant.HIGH_AVAILABILITY)
    subject.aws.stop_task_seconds = 100
    subject.world.failover_event_lag_seconds = 45
    assert subject.soak("database_failover+").summary()["outcomes"]["not_overlapping"] == 1


def test_the_installers_text_about_an_outage_does_not_name_a_stopped_watchdog():
    subject = soak_lab()
    subject.aws.watchdog_explanation = INSTALLERS_SITE_DOWN_TEXT
    assert "must explain the cause" in reasons(subject, "watchdog_stopped")


@pytest.mark.parametrize(("cause", "text", "is_named"), [
    (STORAGE_LOW, "The database is running low on storage.", True),
    (STORAGE_LOW, "Database storage is healthy; follow the runbook.", False),
    (STORAGE_LOW, "Database storage: follow the runbook.", False),
    (CONNECTIONS_HIGH, "The database is close to the limit of its connections.", True),
    (CONNECTIONS_HIGH, "Connections are far below the limit.", False),
    (WATCHDOG_SILENT, "The site is down, or the watchdog has stopped.", False)])
def test_whole_words_name_a_cause(cause, text, is_named):
    assert cause.is_named_by(text) is is_named


@pytest.mark.parametrize("fault_id", ["ecs_task_kill", "database_failover"])
def test_one_lost_task_of_two_does_not_explain_an_outage(fault_id):
    subject = soak_lab(StackVariant.HIGH_AVAILABILITY)
    after(subject, DURING_FIRST_CASE, lambda: subject.world.raise_alarm("OpsAlarmNoHealthyTargets"))
    after(subject, AFTER_RECOVERY + 60, subject.world.clear_alarms)
    explained = "OpsAlarmNoHealthyTargets" in FAULTS[fault_id].explained_alarms(StackVariant.HIGH_AVAILABILITY)
    assert explained is (fault_id == "database_failover")
    assert ("OpsAlarmNoHealthyTargets" in "; ".join(subject.soak(fault_id).summary()["reasons"])) is not explained


def test_the_only_task_lost_does_explain_an_outage():
    fault = FAULTS["ecs_task_kill"]
    assert "OpsAlarmNoHealthyTargets" in fault.explained_alarms(StackVariant.STANDARD)
    overlapped = FAULTS["bad_config_push"].with_second_fault()
    assert "OpsAlarmNoHealthyTargets" not in overlapped.explained_alarms(StackVariant.HIGH_AVAILABILITY)


def test_an_import_that_goes_on_does_not_hide_silent_requests():
    tally = LoadTally()
    for moment in range(0, 100, 10):
        tally.note_success(LoadKind.IMPORT, moment)
    assert tally.longest_silence(0, 100) == 100


@pytest.mark.parametrize(("text", "is_named"), [
    ("The watchdog has stopped reporting.", True),
    ("The watchdog has stopped reporting, or there is a site outage.", False),
    ("The watchdog watches this site.", False), ("x-ops-watchdog has stopped.", False)])
def test_only_words_that_fit_no_other_fault_name_the_cause(text, is_named):
    assert WATCHDOG_SILENT.is_named_by(text) is is_named


def test_news_that_was_there_before_the_fault_is_not_news_of_it():
    subject = soak_lab()
    name = live_failure_fakes.ALARMS["OpsAlarmDatabaseStorage"]
    after(subject, 20, lambda: subject.world.find(
        "cloudwatch-alarm", title=f"Alarm {name} is active", explanation="The database is running out of storage."))
    assert "already has an entry" in reasons(subject, "storage_nearly_full_alarm")


def test_a_stop_of_the_whole_service_stops_every_task_of_a_high_availability_install():
    subject = soak_lab(StackVariant.HIGH_AVAILABILITY)
    assert subject.soak("whole_service_stop").summary()["outcomes"]["healed"] == 1
    assert subject.aws.did("ecs", "stop-task") == 2
