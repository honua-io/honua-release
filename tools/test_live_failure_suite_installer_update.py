"""Every update of the suite is the installer's own, with the rollback triggers its script chose."""

from __future__ import annotations

from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired

import pytest

from tools.live_failure_fakes import ACCOUNT, ALARMS, INSTALL_RESOURCES, REGION, STACK_ID, STACK_NAME, alarm_arn
from tools.live_failure_installer_fake import TEMPLATE_URL, installer_triggers
from tools.live_failure_lab import lab, red, small_import  # noqa: F401
from tools.live_failure_suite import CASES
from tools.live_failure_suite.installer_update import InstallerUpdateScript, UpdateRequest
from tools.live_failure_suite.procedures import ChangeSetProcedure, CompletedUpdate
from tools.live_failure_suite.suite_runner import PROCEDURES

CHANGE_SET_CASES = sorted(name for name, kind in PROCEDURES.items() if issubclass(kind, ChangeSetProcedure))


@pytest.mark.parametrize("case_id", CHANGE_SET_CASES)
def test_every_update_is_made_by_the_installers_script_with_its_rollback_triggers(case_id):
    subject = lab()
    assert subject.run(case_id).overall == "pass"
    assert len(subject.script.commands) == 1
    assert subject.aws.did("cloudformation", "create-change-set") == 0
    assert subject.world.rollback == installer_triggers()


ONE_ALARM, OTHER_ALARM = installer_triggers(), installer_triggers()
ONE_ALARM["RollbackTriggers"].pop()
OTHER_ALARM["RollbackTriggers"][0]["Arn"] = alarm_arn(ALARMS["OpsAlarmTargetLatency"])


@pytest.mark.parametrize("case_id", ["bake_time_synthetic_probe", "upgrade_good_config"])
@pytest.mark.parametrize(("rollback", "expected"), [
    ({}, "set no rollback triggers"),
    ({"RollbackTriggers": [], "MonitoringTimeInMinutes": 10}, "set no rollback triggers"),
    (ONE_ALARM, "are not the install's release error alarms"),
    (OTHER_ALARM, "are not the install's release error alarms"),
    ({**installer_triggers(), "MonitoringTimeInMinutes": 0}, "have no monitoring time"),
    ({"RollbackTriggers": installer_triggers()["RollbackTriggers"]}, "have no monitoring time"),
], ids=["none", "empty", "one", "wrong", "zero", "default"])
def test_an_update_customers_could_not_have_undone_is_red_and_discarded(case_id, rollback, expected):
    subject = lab()
    subject.script.rollback = rollback
    red(subject.run(case_id), expected)
    assert subject.aws.did("cloudformation", "execute-change-set") == 0
    assert subject.aws.did("cloudformation", "delete-change-set") == 1


def test_a_refusal_of_the_installers_script_is_red_and_says_why_without_private_values():
    subject = lab()
    subject.script.refusal = f"cannot update {STACK_ID}: not a test stack"
    summary = subject.run("upgrade_good_config")
    red(summary, "the installer's update script ended with exit code 1")
    red(summary, "not a test stack")
    assert ACCOUNT not in summary.results[0].error


def test_an_update_is_judged_without_the_time_cloudformation_watched_it():
    summary = lab().run("upgrade_good_config")
    [result] = summary.results
    assert summary.overall == "pass"
    assert result.recovery_clock["secondsSinceUpdateStarted"] == pytest.approx(result.recovery_seconds + 600)


COMPLETED_UPDATES = sorted(name for name, kind in PROCEDURES.items() if issubclass(kind, CompletedUpdate))


@pytest.mark.parametrize("case_id", COMPLETED_UPDATES)
@pytest.mark.parametrize("seconds_before_the_release", [30, 640], ids=["fast", "slower than the monitoring time"])
def test_an_update_that_completes_unmonitored_is_red_however_long_it_took(
        monkeypatch, case_id, seconds_before_the_release):
    monkeypatch.setattr("tools.live_failure_fakes.RELEASE_SECONDS", seconds_before_the_release)
    subject = lab()
    subject.aws.updates.monitors = False
    red(subject.run(case_id), "but its alarms are to be watched for 600 s")


def test_an_update_whose_monitoring_cannot_be_measured_is_red():
    subject = lab()
    subject.aws.overrides["cloudformation", "describe-stack-events"] = lambda *_: {"StackEvents": []}
    red(subject.run("upgrade_good_config"), "cannot be measured")


def test_a_slow_update_is_awaited_through_its_monitoring_time_and_red_for_its_own_slowness(monkeypatch):
    limit = CASES["expired_credential"].pass_rule.max_recovery_seconds
    monkeypatch.setattr("tools.live_failure_fakes.RELEASE_SECONDS", limit)
    summary = lab().run("expired_credential")
    red(summary, "RTO exceeded")
    assert summary.results[0].recovery_clock["secondsSinceUpdateStarted"] > limit + 600


INSTALL_CHANGE = {"LogicalResourceId": "LaunchStack", "Action": "Modify", "Replacement": "False"}


@pytest.mark.parametrize("answer", [
    {"changes": [{**INSTALL_CHANGE, "Replacement": "True"}]},
    {"changes": [{**INSTALL_CHANGE, "Action": "Remove"}]},
    {"changes": [{**INSTALL_CHANGE, "LogicalResourceId": "Other"}]},
    {"changes": [INSTALL_CHANGE, {**INSTALL_CHANGE, "LogicalResourceId": "Other"}]},
    {"changes": []},
    {"changes": [INSTALL_CHANGE], "NextToken": "2"},
], ids=["replaced", "removed", "other", "more", "none", "next page"])
def test_an_update_that_does_more_than_modify_the_install_is_discarded(answer):
    subject = lab()
    subject.aws.overrides["cloudformation", "describe-change-set"] = lambda *_: {
        "Status": "CREATE_COMPLETE", "RollbackConfiguration": installer_triggers(),
        "Changes": [{"ResourceChange": change} for change in answer["changes"]],
        **{key: value for key, value in answer.items() if key != "changes"}}
    red(subject.run("upgrade_good_config"), "does more than update the install in place")
    assert subject.aws.did("cloudformation", "execute-change-set") == 0
    assert subject.aws.did("cloudformation", "delete-change-set") == 1


def test_an_install_without_one_of_the_release_error_alarms_is_not_updated(monkeypatch):
    monkeypatch.delitem(INSTALL_RESOURCES, "OpsAlarmEdge5xx")
    subject = lab()
    subject.script.rollback = ONE_ALARM
    red(subject.run("upgrade_good_config"), "the install lacks one of the alarms")
    assert subject.aws.did("cloudformation", "execute-change-set") == 0


def test_the_scripts_own_error_leaves_no_private_value_in_the_exception():
    refusal = CompletedProcess([], 7, "", f"wrong account for {STACK_ID}\nin {ACCOUNT}")
    script = InstallerUpdateScript(Path("harness"), REGION, TEMPLATE_URL, lambda *_args, **_options: refusal)
    with pytest.raises(RuntimeError, match="exit code 7: wrong account") as refused:
        script(UpdateRequest(STACK_NAME, (), ()))
    assert ACCOUNT not in str(refused.value) and STACK_NAME not in str(refused.value)


@pytest.mark.parametrize("output", ["", "{}", '{"Id": "arn:aws:s3:::not-a-change-set"}'])
def test_a_script_that_names_no_change_set_is_an_error(output):
    script = InstallerUpdateScript(
        Path("harness"), REGION, TEMPLATE_URL, lambda command, **_options: CompletedProcess(command, 0, output, ""))
    with pytest.raises(RuntimeError, match="named no change set"):
        script(UpdateRequest(STACK_NAME, (), ()))


def test_a_script_that_hangs_is_an_error():
    def hang(command, timeout, **_options):
        raise TimeoutExpired(command, timeout)

    with pytest.raises(TimeoutError, match="timed out"):
        InstallerUpdateScript(Path("harness"), REGION, TEMPLATE_URL, hang)(UpdateRequest(STACK_NAME, (), ()))
