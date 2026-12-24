"""A task stopped while it runs an import: every way the import, its publication and the clean-up may end."""

from __future__ import annotations

import pytest

from tools.live_failure_fake_service import (
    CANCELLED,
    COMPLETED,
    FAILED,
    JOB_SECONDS,
    NO_ANSWER,
    PUBLISH_SECONDS,
    SYNCHRONOUS_PUBLISH_ROWS,
)
from tools.live_failure_lab import HA, Lab, lab, red, small_import  # noqa: F401
from tools.live_failure_suite import worker_job


def test_imports_that_were_never_interrupted_are_cancelled():
    subject = lab()
    submit = subject.service._import

    def submit_then_lose_health(options):
        if subject.service.jobs:
            subject.world.desired = 2
        return submit(options)

    subject.service._import = submit_then_lose_health
    red(subject.run("worker_killed_mid_job"), "nothing was injected")
    imports = [job for job in subject.service.jobs.values() if job.rows > 1]
    assert imports and {job.outcome for job in imports} == {CANCELLED}


def test_a_failed_import_that_nobody_is_told_about_is_red():
    subject = lab()
    subject.world.find = lambda _rule: None
    red(subject.run("worker_killed_mid_job"), "does not report a failed job")


@pytest.mark.parametrize("outcome", [COMPLETED, FAILED])
def test_an_interrupted_import_may_finish_or_fail_cleanly(outcome):
    subject = lab()
    subject.service.interrupted_outcome = outcome
    assert subject.run("worker_killed_mid_job").overall == "pass"
    assert (subject.service.tables, subject.service.services) == ({}, {})


def test_an_interrupted_import_that_ends_cancelled_is_red():
    subject = lab()
    subject.service.interrupted_outcome = CANCELLED
    red(subject.run("worker_killed_mid_job"), "ended Cancelled, although nobody cancelled it")


@pytest.mark.parametrize("outcome", ["Failed", "Cancelled"])
def test_an_import_that_cannot_be_published_is_red_and_its_table_removed(outcome):
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    subject.service.publish_outcome = outcome
    red(subject.run("worker_killed_mid_job"), f"publishing the table ended {outcome}")
    assert subject.service.tables == {}


def test_clean_up_waits_for_a_publish_job_that_is_still_running(monkeypatch):
    monkeypatch.setattr(worker_job, "PUBLISH_LIMIT_SECONDS", PUBLISH_SECONDS / 2 + 10)
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    summary = subject.run("worker_killed_mid_job")
    red(summary, "timed out waiting for the imported table to be published")
    assert "clean-up failed" not in summary.results[0].error
    assert (subject.service.tables, subject.service.services) == ({}, {})


def test_clean_up_never_drops_a_table_that_is_still_being_published(monkeypatch):
    monkeypatch.setattr(worker_job, "PUBLISH_LIMIT_SECONDS", 30.0)
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    summary = subject.run("worker_killed_mid_job")
    red(summary, "timed out waiting for a table's publication to end")
    assert "DELETE" not in summary.results[0].error
    assert "gate_job_run_1_0" in subject.service.tables


def test_clean_up_removes_what_it_can_and_reports_every_table_it_cannot():
    subject = lab(HA)
    subject.service.kept_tables = {"gate_job_run_1_1", "gate_job_run_1_2"}
    summary = subject.run("worker_killed_mid_job")
    red(summary, "/gate_job_run_1_1 answered 409")
    red(summary, "/gate_job_run_1_2 answered 409")
    assert set(subject.service.tables) == {"gate_job_run_1_1", "gate_job_run_1_2"}


def test_a_service_that_cannot_be_removed_does_not_keep_its_table_from_being_tried():
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    subject.service.refuse_removal = True
    summary = subject.run("worker_killed_mid_job")
    red(summary, "/services/gate_job_run_1_0 answered 409")
    red(summary, "/tables/public/gate_job_run_1_0 answered 409")


def fail_job_reads(subject: Lab, statuses: list[int]) -> None:
    """The next job reads after the task has been stopped end this way."""
    stop_task = subject.world.stop_task

    def stop_then_fail_reads():
        subject.service.failed_job_reads = list(statuses)
        return stop_task()

    subject.world.stop_task = stop_then_fail_reads


@pytest.mark.parametrize("status", [NO_ANSWER, 500, 503])
def test_a_job_read_that_the_service_cannot_answer_is_repeated(status):
    subject = lab()
    fail_job_reads(subject, [status])
    assert subject.run("worker_killed_mid_job").overall == "pass"
    assert subject.service.failed_job_reads == []


def test_a_publish_job_read_that_the_service_cannot_answer_is_repeated():
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    publish = subject.service._publish

    def publish_then_fail_a_read(layer):
        if layer["table"].startswith("gate_job"):
            subject.service.failed_job_reads = [503]
        return publish(layer)

    subject.service._publish = publish_then_fail_a_read
    assert subject.run("worker_killed_mid_job").overall == "pass"
    assert subject.service.failed_job_reads == []


def test_a_refused_job_read_ends_the_case():
    subject = lab()
    fail_job_reads(subject, [404])
    red(subject.run("worker_killed_mid_job"), "answered 404")


def test_job_reads_that_never_succeed_end_with_the_time_limit():
    subject = lab()
    fail_job_reads(subject, [503] * 10_000)
    red(subject.run("worker_killed_mid_job"), "timed out waiting for the install to recover")


def test_the_import_progress_at_the_fault_is_recorded():
    [result] = lab().run("worker_killed_mid_job").results
    [clean] = [item for item in result.assertions if item.name == "no_partial_layer"]
    assert len(clean.measured) == 2
    for progress in clean.measured:
        assert 0 < progress["rowsProcessed"] < SYNCHRONOUS_PUBLISH_ROWS
        assert 5 <= progress["secondsSinceQueued"] < JOB_SECONDS


def test_an_interrupted_import_that_leaves_a_partial_table_is_red():
    subject = lab()
    subject.service.leave_partial_table = True
    red(subject.run("worker_killed_mid_job"), "left a partial table")


def test_an_import_that_ended_before_the_fault_proves_nothing(monkeypatch):
    monkeypatch.setattr("tools.live_failure_fake_service.JOB_SECONDS", 2.0)
    red(lab().run("worker_killed_mid_job"), "raise JOB_ROWS")


def test_an_import_that_completes_on_the_stopped_task_was_not_interrupted():
    subject = lab()
    read_job = subject.service._job

    def finished_before_the_stop(job_id):
        job = read_job(job_id)
        worker = subject.service.world.experiment.get("target", "").rsplit("/", 1)[-1]
        return {**job, "status": 2, "instanceId": worker} if worker and job["status"] == 3 else job

    subject.service._job = finished_before_the_stop
    red(subject.run("worker_killed_mid_job"), "nothing interrupted it")
