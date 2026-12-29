"""Which watchdog notices a case may meet, and which stay red whatever follows them."""

from __future__ import annotations

import pytest

from tools.live_failure_lab import HA, Lab, lab, red


UNTOLERATED_STAGES = (
    "diagnosed:server_wedged", "action:requested", "action:unknown", "action:rate_limited", "action:suppressed",
    "needs_person", "probe_blocked", "probe_unexpected", "observed", "diagnosed:facts_unavailable", "some_new_stage")


def report_stages(subject: Lab, *stages: tuple[float, str]) -> None:
    """Report one incident's stages, each so many seconds after the fault began."""
    def begin(fault):
        def begun():
            for seconds, stage in stages:
                subject.world.time.after(seconds, lambda stage=stage: subject.world.report_watchdog_stage(stage))
            return fault()
        return begun

    subject.world.stop_task = begin(subject.world.stop_task)
    subject.world.fail_over = begin(subject.world.fail_over)


@pytest.mark.parametrize(("case_id", "stage"), [
    ("ecs_task_kill", "diagnosed:tasks_unhealthy"), ("ecs_task_kill", "diagnosed:deployment_unknown"),
    ("ecs_task_kill", "recovered"),
    ("database_failover", "diagnosed:tasks_unhealthy"), ("database_failover", "diagnosed:deployment_unknown"),
    ("database_failover", "diagnosed:database_unavailable"), ("database_failover", "recovered")])
def test_a_watchdog_notice_of_the_outage_itself_is_tolerated(case_id, stage):
    subject = lab(HA)
    report_stages(subject, (50, stage))
    assert subject.run(case_id).overall == "pass"


@pytest.mark.parametrize("recovers", [False, True])
@pytest.mark.parametrize(("case_id", "stage"), [
    *((case_id, stage) for case_id in ("ecs_task_kill", "database_failover") for stage in UNTOLERATED_STAGES),
    ("ecs_task_kill", "diagnosed:database_unavailable")])
def test_any_other_watchdog_notice_is_red_even_when_the_site_recovers(case_id, stage, recovers):
    subject = lab(HA)
    report_stages(subject, (50, "diagnosed:tasks_unhealthy"), (60, stage), *([(100, "recovered")] if recovers else []))
    red(subject.run(case_id), f"unexpected ops-inbox entries: watchdog-incident: Watchdog incident: {stage}")


def test_a_watchdog_notice_is_red_in_a_case_that_causes_no_outage():
    subject = lab()
    subject.world.time.after(40, lambda: subject.world.report_watchdog_stage("diagnosed:tasks_unhealthy"))
    red(subject.run("upgrade_good_config"), "unexpected ops-inbox entries: watchdog-incident")


@pytest.mark.parametrize("own_date", [False, True], ids=["first sighting", "own date"])
def test_a_late_recovery_of_a_judged_incident_needs_no_other_case(own_date):
    subject = lab()
    report_stages(subject, (50, "diagnosed:tasks_unhealthy"))

    def recover():
        if own_date:
            subject.world.findings = []
        subject.world.report_watchdog_stage("recovered")

    execute = subject.aws.updates.execute

    def recover_in_the_next_case(name):
        execute(name)
        subject.world.time.after(20, recover)

    subject.aws.updates.execute = recover_in_the_next_case
    summary = subject.run("ecs_task_kill", "upgrade_good_config")
    assert summary.overall == "pass", summary.reasons


@pytest.mark.parametrize("stages", [("needs_person",), ("action:requested", "recovered"), ("diagnosed:tasks_unhealthy",)])
def test_a_late_worse_stage_of_a_judged_incident_is_red(stages):
    subject = lab()
    report_stages(subject, (50, "diagnosed:deployment_unknown"))
    execute = subject.aws.updates.execute

    def worsen_in_the_next_case(name):
        execute(name)
        for index, stage in enumerate(stages):
            subject.world.time.after(20 + 20 * index, lambda stage=stage: subject.world.report_watchdog_stage(stage))

    subject.aws.updates.execute = worsen_in_the_next_case
    red(subject.run("ecs_task_kill", "upgrade_good_config"),
        f"outside every case: watchdog-incident: Watchdog incident: {stages[0]}")


def test_a_recovery_of_an_incident_no_case_judged_is_red():
    subject = lab()
    report_stages(subject, (50, "diagnosed:tasks_unhealthy"))
    execute = subject.aws.updates.execute

    def another_recovery(name):
        execute(name)
        subject.world.time.after(20, lambda: subject.world.report_watchdog_stage("recovered", "incident-2"))

    subject.aws.updates.execute = another_recovery
    red(subject.run("ecs_task_kill", "upgrade_good_config"), "Watchdog incident: recovered")


@pytest.mark.parametrize(("checked", "overall"), [
    ({"workloadId": "sign-in-providers"}, "pass"), ({"workloadId": "sign-in-failures"}, "pass"),
    ({"workloadId": "release-feed"}, "fail"), ({}, "fail")])
def test_only_a_self_check_that_reads_the_database_may_fail_during_a_failover(checked, overall):
    subject = lab(HA)
    subject.world.failed_check = checked
    assert subject.run("database_failover").overall == overall


def test_a_failed_self_check_is_red_in_every_other_case():
    subject = lab()
    subject.world.time.after(40, lambda: subject.world.find(
        "self-check-unavailable", subject={"workloadId": "sign-in-providers"}))
    red(subject.run("ecs_task_kill"), "unexpected ops-inbox entries: self-check-unavailable: sign-in-providers")
