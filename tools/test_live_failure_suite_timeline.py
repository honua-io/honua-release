"""The summary shows where the time of every stack update went, and only a call AWS refuses changes its verdict."""

from __future__ import annotations

import json

import pytest

from launch_stack_aws import AwsCommandError
from tools.live_failure_fakes import ACCOUNT, INSTALL_ID
from tools.live_failure_lab import Lab, lab, red, small_import  # noqa: F401
from tools.live_failure_suite.models import OutcomeStatus
from tools.live_failure_suite.suite_runner import PROCEDURES
from tools.live_failure_suite.procedures import ChangeSetProcedure
from tools.live_failure_suite.update_timeline import UpdateTimeline

CHANGE_SET_CASES = sorted(name for name, kind in PROCEDURES.items() if issubclass(kind, ChangeSetProcedure))
STACK_READS = ("cloudformation", "describe-stack-events")


def timeline_of(subject: Lab, case_id: str) -> dict:
    [result] = subject.run(case_id).results
    return json.loads(json.dumps(result.to_dict()))["notes"]["timeline"]


def failing(code: str, *command: str):
    def fail(*_command):
        raise AwsCommandError(f"aws {command[0]} {command[1]} failed ({code}): {ACCOUNT}", code)

    return fail


def answer_only_the_timeline(monkeypatch, subject: Lab, answer) -> None:
    """The verdict and the cause evidence read the stack's events too, and get the real ones."""
    collect = UpdateTimeline.collect

    def collect_with_the_answer(*arguments):
        subject.aws.overrides[STACK_READS] = answer
        try:
            return collect(*arguments)
        finally:
            del subject.aws.overrides[STACK_READS]

    monkeypatch.setattr(UpdateTimeline, "collect", collect_with_the_answer)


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
    subject.world.time.after(60, lambda: subject.world.record_event((INSTALL_ID, "Listener"), "UPDATE_IN_PROGRESS"))
    slowest = timeline_of(subject, "upgrade_good_image")["slowestResources"][0]
    assert (slowest["resource"], slowest["status"]) == ("Listener", "UPDATE_IN_PROGRESS")


def test_the_timeline_names_no_account_and_no_task_address():
    written = json.dumps(timeline_of(lab(), "upgrade_good_image"))
    assert ACCOUNT not in written and "10.0.0." not in written and "arn:" not in written


@pytest.mark.parametrize("code, status", [("Throttling", OutcomeStatus.PASS), ("AccessDenied", OutcomeStatus.RIG_FAULT)])
def test_a_part_that_cannot_be_read_says_so_and_only_a_refusal_changes_the_verdict(monkeypatch, code, status):
    subject = lab()
    answer_only_the_timeline(monkeypatch, subject, failing(code, *STACK_READS))
    [result] = subject.run("upgrade_good_config").results
    found = result.notes["timeline"]
    assert result.status is status
    for stack in ("test stack", "install stack"):
        assert code in found["stackStatuses"][stack]["notCollected"]
    assert ACCOUNT not in json.dumps(found) and found["changeSetExecutedAt"]


def test_targets_that_cannot_be_read_leave_the_rest_of_the_timeline():
    subject = lab()
    targets = ("elbv2", "describe-target-health")
    subject.world.time.after(130, lambda: subject.aws.overrides.update({targets: failing("AccessDenied", *targets)}))
    found = timeline_of(subject, "upgrade_good_config")
    assert ACCOUNT not in json.dumps(found) and found["changeSetExecutedAt"]


def test_a_look_for_the_new_task_that_fails_does_not_change_the_verdict(monkeypatch):
    def time_out(_timeline):
        raise TimeoutError(f"no answer from {ACCOUNT}")

    monkeypatch.setattr("tools.live_failure_suite.update_timeline.UpdateTimeline._note_new_task", time_out)
    [result] = lab().run("upgrade_good_config").results
    assert result.status is OutcomeStatus.PASS
    assert "TimeoutError" in result.notes["timeline"]["firstNewHealthyTask"]["notCollected"]
    assert ACCOUNT not in json.dumps(result.notes)


def test_an_event_in_an_unknown_form_does_not_change_the_verdict(monkeypatch):
    subject = lab()
    answer_only_the_timeline(
        monkeypatch, subject, lambda *_: {"StackEvents": [{"Timestamp": "2099-01-01T00:00:00+00:00"}]})
    [result] = subject.run("upgrade_good_config").results
    assert result.status is OutcomeStatus.PASS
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
