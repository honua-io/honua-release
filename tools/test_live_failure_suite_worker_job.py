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
    USUAL_IMPORT_ROWS,
    Answer,
    Job,
)
from tools.live_failure_lab import HA, STANDARD, Lab, lab, red, small_import  # noqa: F401
from tools.live_failure_suite.assertions import observation_from_dict
from tools.live_failure_suite.service_api import ServiceApi, ServiceError
from tools.live_failure_suite import StackVariant, SuiteSummary, render_summary_markdown, worker_job

# The server's default Limits:Imports:MaxImportSize.
SERVER_UPLOAD_LIMIT_BYTES = 500 * 1024 * 1024
# Read before the lab makes every import small.
LIVE_JOB_ROWS = worker_job.JOB_ROWS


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
    subject.world.find = lambda _rule, **_facts: None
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
    assert "imported_gate_job_run_1_0" in subject.service.tables


def test_a_server_without_a_route_to_delete_tables_is_red_and_names_every_table_of_the_case():
    subject = lab(HA)
    subject.service.lacks_table_delete = True
    summary = subject.run("worker_killed_mid_job")
    left = [name for name in subject.service.tables if name.startswith("imported_gate_job_")]
    assert len(left) > 1 and subject.service.services == {}
    for table in left:
        red(summary, f"the server image has no route to delete imported tables, so public.{table} was left behind")


def test_an_imported_table_that_is_already_gone_is_not_a_missing_route_and_the_others_are_dropped():
    subject = lab(HA)
    delete = subject.service._delete

    def delete_after_somebody_else(path):
        if path.endswith("/imported_gate_job_run_1_1"):
            subject.service.tables.pop("imported_gate_job_run_1_1", None)
        return delete(path)

    subject.service._delete = delete_after_somebody_else
    summary = subject.run("worker_killed_mid_job")
    red(summary, "/imported_gate_job_run_1_1 answered 404")
    assert "has no route" not in "; ".join(summary.reasons) and subject.service.tables == {}


def test_clean_up_removes_what_it_can_and_reports_every_table_it_cannot():
    subject = lab(HA)
    subject.service.kept_tables = {"imported_gate_job_run_1_1", "imported_gate_job_run_1_2"}
    summary = subject.run("worker_killed_mid_job")
    red(summary, "/imported_gate_job_run_1_1 answered 409")
    red(summary, "/imported_gate_job_run_1_2 answered 409")
    assert set(subject.service.tables) == {"imported_gate_job_run_1_1", "imported_gate_job_run_1_2"}


def test_a_service_that_cannot_be_removed_does_not_keep_its_table_from_being_tried():
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    subject.service.refuse_removal = True
    summary = subject.run("worker_killed_mid_job")
    red(summary, "/services/gate_job_run_1_0 answered 409")
    red(summary, "/tables/public/imported_gate_job_run_1_0 answered 409")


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
        if layer["table"].startswith("imported_gate_job"):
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


def test_an_import_that_ended_before_the_fault_proves_nothing():
    subject = import_lasting(2)
    red(subject.run("worker_killed_mid_job"), "raise JOB_ROWS")


def import_lasting(seconds: float, variant: StackVariant = STANDARD) -> Lab:
    """An install whose imports of the first attempt's size take this long."""
    subject = lab(variant)
    subject.service.rows_per_second = USUAL_IMPORT_ROWS / seconds
    subject.service.interrupted_outcome = COMPLETED
    return subject


def imports_of(subject: Lab) -> list[Job]:
    return [job for job in subject.service.jobs.values() if job.rows > 1]


def attempts_of(summary: SuiteSummary) -> list[dict]:
    [result] = summary.results
    return result.to_dict()["notes"]["attempts"]


@pytest.mark.parametrize("variant", [STANDARD, HA])
def test_an_import_that_outruns_the_stopped_task_is_tried_again_with_a_bigger_one(variant):
    subject = import_lasting(140, variant)
    summary = subject.run("worker_killed_mid_job")
    assert summary.overall == "pass", summary.reasons
    first, second = attempts_of(summary)
    assert (first["status"], second["status"]) == ("inconclusive", "pass")
    assert first["rowsPerImport"] == USUAL_IMPORT_ROWS < second["rowsPerImport"]
    for attempt in (first, second):
        assert all(progress["rowsProcessed"] > 0 for progress in attempt["progressAtFault"])
    assert {item["endedOnStoppedTask"] for item in first["imports"] if item["ranOnStoppedTask"]} == {True}
    assert {item["endedOnStoppedTask"] for item in second["imports"] if item["ranOnStoppedTask"]} == {False}
    assert subject.aws.experiment_tokens.keys() == {"run-1-worker-killed-mid-job", "run-1-a2-worker-killed-mid-job"}
    assert (subject.service.tables, subject.service.services) == ({}, {})


def test_attempts_that_all_prove_nothing_end_the_case_red_and_say_so():
    subject = import_lasting(70)
    summary = subject.run("worker_killed_mid_job")
    red(summary, "inconclusive: ")
    red(summary, "2 of 2 attempts")
    assert summary.counts["inconclusive"] == 1 and summary.counts["pass"] == summary.counts["unexpected_fail"] == 0
    assert [item["status"] for item in attempts_of(summary)] == ["inconclusive", "inconclusive"]
    assert "| `inconclusive` |" in render_summary_markdown(summary)
    assert f"attempt 1: {USUAL_IMPORT_ROWS} rows per import" in render_summary_markdown(summary)


def test_no_second_attempt_starts_without_the_time_for_it():
    subject = import_lasting(140)
    subject.minutes = 60
    summary = subject.run("worker_killed_mid_job")
    red(summary, "1 of 2 attempts, because the run has no time for another")
    assert len(imports_of(subject)) == 2


def test_a_second_attempt_leaves_the_later_cases_their_time():
    subject = import_lasting(140)
    subject.minutes = 120
    assert subject.run("worker_killed_mid_job").overall == "pass"
    subject = import_lasting(140)
    subject.minutes = 120
    later = ("bake_time_synthetic_probe", "upgrade_good_image", "upgrade_good_config")
    summary = subject.run("worker_killed_mid_job", *later)
    red(summary, "1 of 2 attempts, because the run has no time for another")
    assert [item.status.value for item in summary.results] == ["inconclusive", "pass", "pass", "pass"]


def lose_rows(subject: Lab) -> None:
    subject.service.lost_rows = 1


def report_something_else(subject: Lab) -> None:
    subject.world.time.after(300, lambda: subject.world.find("disk-full"))


def lose_a_write(subject: Lab) -> None:
    subject.service.lose_writes_after = 200


def keep_a_table(subject: Lab) -> None:
    subject.service.kept_tables = {"imported_gate_job_run_1_0"}


@pytest.mark.parametrize(("spoil", "reason"), [
    (lose_rows, f"completed with {USUAL_IMPORT_ROWS - 1} of {USUAL_IMPORT_ROWS} rows"),
    (report_something_else, "unexpected ops-inbox entries: disk-full"),
    (lose_a_write, "data loss probe checksum mismatch"),
    (keep_a_table, "/imported_gate_job_run_1_0 answered 409"),
])
def test_an_attempt_that_proves_nothing_does_not_hide_a_failure_seen_in_it(spoil, reason):
    subject = import_lasting(140)
    spoil(subject)
    summary = subject.run("worker_killed_mid_job")
    red(summary, reason)
    [attempt] = attempts_of(summary)
    assert attempt["status"] == "unexpected_fail" and reason in attempt["error"]
    assert summary.counts["unexpected_fail"] == 1


def test_one_import_that_moved_to_another_task_is_enough():
    subject = import_lasting(400)
    submit = subject.service._import

    def first_one_is_shorter(options):
        accepted = submit(options)
        [first, *others] = imports_of(subject) or [None]
        if first and not others:
            first.started -= 300
        return accepted

    subject.service._import = first_one_is_shorter
    summary = subject.run("worker_killed_mid_job")
    assert summary.overall == "pass", summary.reasons
    [attempt] = attempts_of(summary)
    assert attempt["status"] == "pass"
    assert [item["endedOnStoppedTask"] for item in attempt["imports"]] == [True, False]


def test_an_import_that_fails_by_itself_on_the_stopped_task_is_red():
    subject = import_lasting(400)
    stop_task = subject.world.stop_task

    def fail_imports():
        subject.world.find("background-job-failed")
        for job in imports_of(subject):
            job.outcome, job.error_code = FAILED, "import.source_invalid"

    subject.world.stop_task = lambda: (subject.world.time.after(5, fail_imports), stop_task())[1]
    summary = subject.run("worker_killed_mid_job")
    red(summary, "an import that nothing interrupted ended Failed (import.source_invalid)")
    assert [item["status"] for item in attempts_of(summary)] == ["unexpected_fail"]


@pytest.mark.parametrize(("status", "overall"), [(503, "pass"), (NO_ANSWER, "pass"), (404, "pass"), (403, "fail")])
def test_a_row_count_is_asked_for_again_unless_the_service_refuses_it(status, overall):
    subject = import_lasting(400)
    request, refused = ServiceApi.request, []

    def refuse_first_count(api, method, path, **options):
        if options.get("timeout") == worker_job.COUNT_TIMEOUT_SECONDS and not refused:
            refused.append(path)
            raise ServiceError(f"GET {path} answered {status}", status)
        return request(api, method, path, **options)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ServiceApi, "request", refuse_first_count)
        assert subject.run("worker_killed_mid_job").overall == overall
    assert refused


def test_a_recorded_inconclusive_case_is_still_inconclusive_when_read_back():
    read = observation_from_dict({"caseId": "worker_killed_mid_job", "executed": True, "inconclusive": "nothing moved"})
    assert read.inconclusive == "nothing moved"


def test_an_entry_between_two_attempts_is_judged_by_the_run():
    subject = import_lasting(140)
    stop_task, drop = subject.world.stop_task, subject.service._delete

    def drop_and_report(path):
        subject.world.time.after(8, lambda: subject.world.find("disk-full"))
        return drop(path)

    subject.service._delete = drop_and_report
    subject.world.stop_task = lambda: (setattr(subject.service, "_delete", drop)
                                       if len(imports_of(subject)) > 2 else None, stop_task())[1]
    red(subject.run("worker_killed_mid_job"), "outside every case: disk-full")


def test_the_import_outlasts_the_stopped_task_and_passes_the_server_s_limits():
    needed = worker_job.MEASURED_ROWS_PER_SECOND * worker_job.SECONDS_TO_OUTLAST
    assert worker_job.SECONDS_TO_OUTLAST >= 60 + 30 + 120
    assert LIVE_JOB_ROWS >= 1.4 * needed
    longest_row = max(len(row) for row in worker_job.job_rows(5000)) + len(str(worker_job.LARGEST_JOB_ROWS))
    assert worker_job.LARGEST_JOB_ROWS * longest_row < SERVER_UPLOAD_LIMIT_BYTES
    assert worker_job.JOB_FINISH_LIMIT_SECONDS >= 3 * worker_job.LARGEST_JOB_ROWS / worker_job.MEASURED_ROWS_PER_SECOND
    assert worker_job.PUBLISH_LIMIT_SECONDS >= worker_job.LARGEST_JOB_ROWS * 200e-6


@pytest.mark.parametrize("accepted", [True, False])
def test_a_publication_whose_answer_was_lost_leaves_no_service_and_no_table(accepted):
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    publish = subject.service._publish

    def publish_and_lose_the_answer(layer):
        if not layer["table"].startswith("imported_gate_job"):
            return publish(layer)
        if accepted:
            publish(layer)
        raise ConnectionError("connection reset")

    subject.service._publish = publish_and_lose_the_answer
    summary = subject.run("worker_killed_mid_job")
    red(summary, "got no answer")
    assert "clean-up failed" not in summary.results[0].error
    assert (subject.service.tables, subject.service.services) == ({}, {})


@pytest.mark.parametrize(("seconds", "overall"), [(20, "pass"), (90, "fail")])
def test_a_new_layer_may_be_unknown_for_a_moment(seconds, overall):
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    answer, first_asked = subject.service._features, []

    def unknown_at_first(method, path, options):
        if subject.service.table_of(path).startswith("imported_gate_job"):
            first_asked.append(subject.world.time.now)
            if subject.world.time.now < first_asked[0] + seconds:
                return Answer(404)
        return answer(method, path, options)

    subject.service._features = unknown_at_first
    assert subject.run("worker_killed_mid_job").overall == overall
