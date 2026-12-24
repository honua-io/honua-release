"""The summary shows where the time of every stack update went, and its verdict never depends on it."""

from __future__ import annotations

import json

import pytest

from launch_stack_aws import AwsCommandError
from tools.live_failure_fakes import ACCOUNT, INSTALL_ID
from tools.live_failure_lab import Lab, lab, red, small_import  # noqa: F401
from tools.live_failure_suite.models import OutcomeStatus
from tools.live_failure_suite.suite_runner import PROCEDURES
from tools.live_failure_suite.procedures import ChangeSetProcedure

CHANGE_SET_CASES = sorted(name for name, kind in PROCEDURES.items() if issubclass(kind, ChangeSetProcedure))
STACK_READS = ("cloudformation", "describe-stack-events")


def timeline_of(subject: Lab, case_id: str) -> dict:
    [result] = subject.run(case_id).results
    return json.loads(json.dumps(result.to_dict()))["notes"]["timeline"]


def refuse_after_the_change(subject: Lab, *command: str) -> None:
    """The reads the verdict itself needs still answer; only those of a finished case are refused."""
    def refuse(*_command):
        raise AwsCommandError(f"aws {command[0]} {command[1]} failed (AccessDenied): {ACCOUNT}", "AccessDenied")

    subject.aws.overrides[command] = refuse


def test_eight_cases_change_the_stack():
    assert len(CHANGE_SET_CASES) == 8


@pytest.mark.parametrize("case_id", CHANGE_SET_CASES)
def test_every_stack_update_has_a_timeline(case_id):
    found = timeline_of(lab(), case_id)
    assert found["changeSetExecutedAt"]
    for stack in ("test stack", "install stack"):
        first, *_, last = found["stackStatuses"][stack]
        assert first["status"] == "UPDATE_IN_PROGRESS" and first["secondsSinceExecuted"] >= 0
        assert last["status"] in ("UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE")
    assert {item["resource"] for item in found["slowestResources"]} >= {"TaskDefinition", "Service"}
    assert found["deployments"][0]["created"]["secondsSinceExecuted"] >= 0
    assert found["recovered"]["secondsSinceExecuted"] > 0


def test_a_good_update_shows_its_slowest_resource_its_deployment_and_its_first_new_task():
    found = timeline_of(lab(), "upgrade_good_image")
    slowest, other = found["slowestResources"]
    assert (slowest["resource"], slowest["stack"], slowest["status"]) == ("Service", "install stack", "UPDATE_COMPLETE")
    assert slowest["seconds"] > other["seconds"] == 5
    [deployment] = found["deployments"]
    assert deployment["status"] == "SUCCESSFUL"
    assert deployment["created"]["secondsSinceExecuted"] < deployment["finished"]["secondsSinceExecuted"]
    assert 0 < found["firstNewHealthyTask"]["secondsSinceExecuted"] <= found["recovered"]["secondsSinceExecuted"]


def test_an_update_and_its_undoing_are_separate_changes_and_a_bad_image_never_becomes_healthy():
    found = timeline_of(lab(), "upgrade_bad_image")
    undone = next(item for item in found["stackStatuses"]["install stack"] if "ROLLBACK" in item["status"])
    assert found["firstNewHealthyTask"]["secondsSinceExecuted"] > undone["secondsSinceExecuted"]
    assert {item["seconds"] for item in found["slowestResources"] if item["resource"] == "TaskDefinition"} == {5}


def test_a_resource_that_never_ends_lasts_until_the_last_event():
    subject = lab()
    subject.world.time.after(20, lambda: subject.world.record_event((INSTALL_ID, "Listener"), "UPDATE_IN_PROGRESS"))
    slowest = timeline_of(subject, "upgrade_good_image")["slowestResources"][0]
    assert (slowest["resource"], slowest["status"]) == ("Listener", "UPDATE_IN_PROGRESS")


def test_the_timeline_names_no_account_and_no_task_address():
    written = json.dumps(timeline_of(lab(), "upgrade_good_image"))
    assert ACCOUNT not in written and "10.0.0." not in written and "arn:" not in written


@pytest.mark.parametrize("command", [STACK_READS, ("elbv2", "describe-target-health")])
def test_a_part_that_cannot_be_read_says_so_and_leaves_the_rest_and_the_verdict(command):
    subject = lab()
    if command == STACK_READS:
        refuse_after_the_change(subject, *command)
    else:
        subject.world.time.after(130, lambda: refuse_after_the_change(subject, *command))
    [result] = subject.run("bad_image_deploy" if command == STACK_READS else "upgrade_good_config").results
    found = result.notes["timeline"]
    if command == STACK_READS:
        assert result.status is OutcomeStatus.EXPECTED_FAIL
        for stack in ("test stack", "install stack"):
            assert "AccessDenied" in found["stackStatuses"][stack]["notCollected"]
    assert ACCOUNT not in json.dumps(found)
    assert found["changeSetExecutedAt"]


def test_a_look_for_the_new_task_that_fails_does_not_change_the_verdict(monkeypatch):
    def time_out(_timeline):
        raise TimeoutError(f"no answer from {ACCOUNT}")

    monkeypatch.setattr("tools.live_failure_suite.update_timeline.UpdateTimeline._note_new_task", time_out)
    [result] = lab().run("upgrade_good_config").results
    assert result.status is OutcomeStatus.PASS
    assert "TimeoutError" in result.notes["timeline"]["firstNewHealthyTask"]["notCollected"]
    assert ACCOUNT not in json.dumps(result.notes)


def test_an_event_in_an_unknown_form_does_not_change_the_verdict():
    subject = lab()
    subject.aws.overrides[STACK_READS] = lambda *_: {"StackEvents": [{"Timestamp": "2099-01-01T00:00:00+00:00"}]}
    [result] = subject.run("bad_image_deploy").results
    assert result.status is OutcomeStatus.EXPECTED_FAIL
    assert "KeyError" in result.notes["timeline"]["slowestResources"]["notCollected"]


def test_a_collection_that_breaks_altogether_does_not_change_the_verdict(monkeypatch):
    def broken(*_arguments):
        raise ValueError(f"no timeline for {ACCOUNT}")

    monkeypatch.setattr("tools.live_failure_suite.update_timeline.UpdateTimeline.collect", broken)
    [result] = lab().run("upgrade_good_config").results
    assert result.status is OutcomeStatus.PASS
    assert "ValueError" in result.notes["notCollected"] and ACCOUNT not in result.notes["notCollected"]


def test_a_failed_update_keeps_its_timeline():
    subject = lab()
    subject.aws.updates._roll_back = lambda *_: setattr(subject.world, "status", "UPDATE_COMPLETE")
    summary = subject.run("bad_image_deploy")
    red(summary, "ended UPDATE_COMPLETE")
    assert summary.results[0].notes["timeline"]["changeSetExecutedAt"]


def test_a_refused_password_write_names_the_refused_action():
    subject = lab()
    text = "refused action kms:GenerateDataKey; the message speaks of KMS"

    def refuse(*_command):
        raise AwsCommandError(f"aws secretsmanager put-secret-value failed (AccessDeniedException): {text}")

    subject.aws.overrides["secretsmanager", "put-secret-value"] = refuse
    red(subject.run("expired_credential"), text)
