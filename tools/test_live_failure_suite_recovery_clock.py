"""When the judged recovery starts: at the task's stop, but never later than the outage it caused."""

from __future__ import annotations

import datetime as dt

import pytest

from tools.live_failure_fakes import SHUTDOWN_SECONDS, START, TASK_REPLACEMENT_SECONDS
from tools.live_failure_lab import HA, Lab, lab, outage, red, shown, small_import  # noqa: F401
from tools.live_failure_suite import get_case
from tools.live_failure_suite.evaluator import evaluate_case, render_summary_markdown
from tools.live_failure_suite.models import CaseObservation, OutcomeStatus, ProbeResult

FROM_TASK_STOP = "the end of the action that stopped the task"


def recover_after(subject: Lab, seconds: float) -> None:
    start_task = subject.world.start_task
    subject.world.start_task = lambda: subject.world.time.after(seconds, start_task)


def report_action_end(subject: Lab, end: object) -> None:
    """Answer with this end time once the experiment is over; None leaves the time out."""
    read = subject.aws.fis_get_experiment

    def answer(*_command):
        found = read({}, [])
        action = found["experiment"]["actions"]["action"]
        if action.pop("endTime", None) and end is not None:
            action["endTime"] = end
        return found

    subject.aws.overrides["fis", "get-experiment"] = answer


@pytest.mark.parametrize(("case_id", "at_least"), [
    ("ecs_task_kill", TASK_REPLACEMENT_SECONDS), ("worker_killed_mid_job", SHUTDOWN_SECONDS)])
def test_recovery_is_judged_from_the_stop_of_the_task_and_both_times_are_kept(case_id, at_least):
    summary = lab().run(case_id)
    [result] = summary.results
    clock = result.recovery_clock
    assert result.status is OutcomeStatus.PASS
    assert clock["judgedFrom"] == FROM_TASK_STOP
    assert at_least <= result.recovery_seconds == clock["secondsSinceTaskStopped"] <= at_least + 15
    assert 27 <= clock["secondsSinceExperimentRequested"] - clock["secondsSinceTaskStopped"] <= 28
    assert clock["actionEndedAt"] == clock["taskStoppingAt"] == clock["taskStoppedAt"]
    assert result.to_dict()["recoveryClock"] == clock
    [row] = [line for line in render_summary_markdown(summary).splitlines() if line.startswith(f"| `{case_id}` | failure")]
    assert f"| {clock['secondsSinceTaskStopped']:.1f} | {clock['secondsSinceExperimentRequested']:.1f} |" in row


def test_the_start_up_of_the_experiment_does_not_count_against_the_limit():
    subject = lab()
    recover_after(subject, 100)
    [result] = subject.run("ecs_task_kill").results
    assert result.status is OutcomeStatus.PASS
    assert result.recovery_seconds < 180 < result.recovery_clock["secondsSinceExperimentRequested"]


def test_a_recovery_too_long_after_the_stop_is_red():
    subject = lab()
    recover_after(subject, 125)
    red(subject.run("ecs_task_kill"), "RTO exceeded")


@pytest.mark.parametrize(("end", "reason"), [
    (None, "no readable end time"), ("soon", "no readable end time"), ("2026-12-22T00:01:00", "no readable end time"),
    ((START - dt.timedelta(hours=1)).isoformat(), "before the request"),
    ((START + dt.timedelta(hours=1)).isoformat(), "after the observed recovery")])
def test_an_unusable_end_time_leaves_the_start_up_in_the_judged_time(end, reason):
    subject = lab()
    report_action_end(subject, end)
    [result] = subject.run("ecs_task_kill").results
    clock = result.recovery_clock
    assert clock["judgedFrom"].startswith("the request for the experiment") and reason in clock["judgedFrom"]
    assert result.recovery_seconds == clock["secondsSinceExperimentRequested"] >= 87
    assert clock["secondsSinceTaskStopped"] is None


def test_an_unusable_end_time_does_not_excuse_a_slow_recovery():
    subject = lab()
    recover_after(subject, 100)
    report_action_end(subject, None)
    red(subject.run("ecs_task_kill"), "RTO exceeded")


def test_a_write_that_failed_before_the_action_ended_starts_the_judged_time():
    subject = lab()
    start = subject.aws.fis_start_experiment

    def start_then_break(*command):
        outage(subject, 8, 60)
        return start({}, list(command[2:]))

    subject.aws.overrides["fis", "start-experiment"] = start_then_break
    [result] = subject.run("ecs_task_kill").results
    clock = result.recovery_clock
    assert "first failed write" in clock["judgedFrom"]
    assert clock["secondsSinceTaskStopped"] + 10 < result.recovery_seconds < clock["secondsSinceExperimentRequested"]


def test_task_times_that_cannot_be_read_do_not_fail_the_case():
    subject = lab()
    describe = subject.aws.ecs_describe_tasks

    def deny_the_stopped_one(*command):
        """Only until the case reads all its stopped tasks as evidence, which it does need."""
        if ("--desired-status", "STOPPED") not in [call[-2:] for call in subject.world.calls] and any(
                arn in command for arn in subject.world.stopped_tasks):
            raise TimeoutError("no answer")
        return describe({}, list(command[2:]))

    subject.aws.overrides["ecs", "describe-tasks"] = deny_the_stopped_one
    [result] = subject.run("ecs_task_kill").results
    assert result.status is OutcomeStatus.PASS
    assert (result.recovery_clock["taskStoppingAt"], result.recovery_clock["taskStoppedAt"]) == (None, None)


def test_a_failover_is_still_judged_from_the_request():
    [result] = lab(HA).run("database_failover").results
    assert result.recovery_clock == {}
    assert result.recovery_seconds >= 27 + 70


def test_the_writes_must_be_read_back_after_the_recovery_however_it_is_judged():
    def moment(second: int) -> str:
        return (START + dt.timedelta(seconds=second)).isoformat()

    observation = CaseObservation(
        case_id="ecs_task_kill", executed=True, recovery_seconds=60.0, operator_actions=0, ops_inbox_entries=(),
        recovery_clock={"secondsSinceExperimentRequested": 90.0}, started_at=moment(10), ended_at=moment(200),
        data_probe=ProbeResult("probe", "sum", "sum", moment(0), moment(50), moment(80)),
        extra_checks={"desired_count_restored": {"executed": True, "passed": True}}, cause_evidence=shown("ecs_task_kill"))
    result = evaluate_case(get_case("ecs_task_kill"), observation)
    assert "data probe was verified before recovery" in result.error
