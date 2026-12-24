"""A password rotation may interrupt writes only while old tasks are replaced, and only briefly."""

from __future__ import annotations

import pytest

from tools.live_failure_lab import Lab, lab, outage, red
from tools.live_failure_suite.models import OutcomeStatus


def test_the_interruption_of_a_password_rotation_is_accepted_and_measured():
    [result] = lab().run("expired_credential").results
    assert result.status is OutcomeStatus.PASS
    [bounded] = [item for item in result.assertions if item.name == "rotation_interruption_bounded"]
    measured = bounded.measured
    assert 0 < measured["failedWrites"] < measured["sentWrites"]
    assert 35 <= measured["interruptionSeconds"] <= 50
    started, ended = measured["rotationWindow"]
    first_failure, last_failure = measured["failedWritesAt"]
    assert started < first_failure < last_failure < ended


def test_a_password_rotation_without_an_interruption_passes(monkeypatch):
    monkeypatch.setattr("tools.live_failure_fakes.FakeUpdates._change_password", lambda updates: setattr(
        updates.world, "database_password", updates.world.parameters["ApplicationDatabasePasswordGeneration"]))
    [result] = lab().run("expired_credential").results
    assert result.status is OutcomeStatus.PASS
    [bounded] = [item for item in result.assertions if item.name == "rotation_interruption_bounded"]
    assert (bounded.measured["failedWrites"], bounded.measured["interruptionSeconds"]) == (0, 0)


def break_after(subject: Lab, method: str, starts: float) -> None:
    """Ten seconds of outage, so long after a step of the update."""
    step = getattr(subject.aws.updates, method)

    def step_then_break(*arguments):
        step(*arguments)
        outage(subject, starts, 10)

    setattr(subject.aws.updates, method, step_then_break)


@pytest.mark.parametrize(("method", "starts"), [("execute", 5), ("_complete", 1), ("_complete", 90)], ids=["before", "after", "monitored"])
def test_writes_that_fail_outside_the_rotation_window_are_red(method, starts):
    subject = lab()
    break_after(subject, method, starts)
    red(subject.run("expired_credential"), "outside the rotation window")


def test_writes_that_fail_longer_than_the_documented_rotation_are_red(monkeypatch):
    monkeypatch.setattr("tools.live_failure_fakes.TASK_REPLACEMENT_SECONDS", 150)
    red(lab().run("expired_credential"), "more than the documented 120 s")


def test_writes_that_fail_again_after_the_rotation_are_red():
    subject = lab()
    break_after(subject, "_finish_update", 70)
    red(subject.run("expired_credential"), "broke again after it recovered")


def test_a_write_lost_in_the_rotation_window_is_red():
    subject = lab()
    subject.service.lose_writes_after = 35
    red(subject.run("expired_credential"), "checksum mismatch")


def test_two_short_interruptions_far_apart_in_one_rotation_are_red(monkeypatch):
    monkeypatch.setattr("tools.live_failure_fakes.TASK_REPLACEMENT_SECONDS", 200)
    monkeypatch.setattr("tools.live_failure_fakes.FakeUpdates._change_password", lambda updates: setattr(
        updates.world, "database_password", updates.world.parameters["ApplicationDatabasePasswordGeneration"]))
    subject = lab()
    break_after(subject, "_start_release", 10)
    break_after(subject, "_start_release", 160)
    red(subject.run("expired_credential"), "more than the documented 120 s")
