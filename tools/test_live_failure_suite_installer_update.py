"""Every update of the suite is the installer's own, with the rollback triggers its script chose."""

from __future__ import annotations

from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired

import pytest

from tools.live_failure_fakes import ACCOUNT, ALARMS, REGION, STACK_ID, STACK_NAME, alarm_arn
from tools.live_failure_installer_fake import TEMPLATE_URL, installer_triggers
from tools.live_failure_lab import lab, red, small_import  # noqa: F401
from tools.live_failure_suite.installer_update import InstallerUpdateScript, UpdateRequest
from tools.live_failure_suite.procedures import ChangeSetProcedure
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


def test_an_update_that_completes_before_its_monitoring_time_is_over_is_red():
    subject = lab()
    finish = subject.aws.updates._finish_update
    subject.aws.updates._complete = lambda release: (
        subject.world.finish_deployment(), subject.world.replace_tasks(release), finish())
    red(subject.run("upgrade_good_config"), "completed before its alarms could be watched")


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
