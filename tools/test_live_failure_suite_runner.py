"""Runs the whole suite loop against an in-memory install: the good path, and every way it must end red."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from launch_stack_aws import AwsCommandError
from tools.live_failure_fake_service import COMPLETED, Answer
from tools.live_failure_fakes import ACCOUNT, ALARMS, GOOD_IMAGE, STOP_ALARM, World, fis_template, task_arn
from tools.live_failure_lab import HA, HARD_KILL, STANDARD, Lab, lab, outage, red, small_import  # noqa: F401
from tools.live_failure_suite import CASES
from tools.live_failure_suite.cases import CASE_SETS
from tools.live_failure_suite.assertions import DataProbe
from tools.live_failure_suite.aws_calls import RecordedAws
from tools.live_failure_suite.evaluator import render_summary_markdown
from tools.live_failure_suite.models import OutcomeStatus
from tools.live_failure_suite.probe_layer import ProbeLayer, imported_table
from tools.live_failure_suite.service_api import ServiceError
from tools.live_failure_suite.suite_runner import CaseRunner
from tools.live_failure_suite.waiting import Clock, Deadline, StepTimeout


def test_every_case_runs_and_the_suite_passes_on_an_install_that_recovers():
    ha_cases = [cid for cid, spec in CASES.items() if spec.required_stack_variant not in (STANDARD, HARD_KILL)]
    standard_only = [cid for cid, spec in CASES.items() if spec.required_stack_variant is STANDARD]
    hard_kill_only = list(CASE_SETS["hard-kill"])
    ha_summary = lab(HA).run(*ha_cases)
    standard_summary = lab(STANDARD).run(*standard_only)
    hard_kill = lab(HARD_KILL)
    hard_kill.service.interrupted_outcome = COMPLETED
    hard_kill_summary = hard_kill.run(*hard_kill_only)
    for summary, expected in ((ha_summary, ha_cases), (standard_summary, standard_only), (hard_kill_summary, hard_kill_only)):
        assert summary.reasons == (), [(item.case_id, item.error) for item in summary.results if item.error]
        assert summary.executed_count == summary.planned_count == len(expected)
        assert summary.counts["pass"] == len(expected)
        assert summary.counts["expected_fail"] == 0
    assert len(ha_cases) + len(standard_only) + len(hard_kill_only) == len(CASES) == 14


@pytest.mark.parametrize("case_id", sorted(set(CASES) - {"database_failover", *CASE_SETS["hard-kill"]}))
def test_each_case_also_runs_alone_on_a_standard_install(case_id):
    assert lab().run(case_id).overall == "pass"


def test_an_install_that_never_recovers_is_red_and_reported_as_left_unhealthy():
    subject = lab()
    subject.world.recovers = False
    summary = subject.run("ecs_task_kill", "expired_credential")
    red(summary, "timed out waiting for the install to recover")
    red(summary, "the install was left unhealthy")
    assert subject.aws.did("cloudformation", "execute-change-set") == 0
    assert summary.executed_count == 1


def test_a_slow_recovery_is_measured_and_red():
    subject = lab()
    start_task = subject.world.start_task
    subject.world.start_task = lambda: subject.world.time.after(150, start_task)
    red(subject.run("ecs_task_kill"), "RTO exceeded")


def test_the_summary_sets_every_measured_recovery_beside_its_limit():
    summary = lab().run("ecs_task_kill", "expired_credential")
    task_kill, rotation = (item.to_dict() for item in summary.results)
    assert task_kill["recoveryLimit"] == {"seconds": 180.0, "provisional": False}
    assert rotation["recoveryLimit"] == {"seconds": 600.0, "provisional": True}
    assert 0 < rotation["recoverySeconds"] < 600.0
    report = render_summary_markdown(summary)
    assert "| 180.0 |" in report and "| 600.0 (provisional) |" in report


def test_an_acknowledged_write_that_is_lost_is_red():
    subject = lab()
    subject.service.lose_writes_after = 20
    red(subject.run("ecs_task_kill"), "checksum mismatch")


@pytest.mark.parametrize("status", ["failed", "stopped", "cancelled"])
def test_an_experiment_that_does_not_complete_is_red(status):
    subject = lab()
    subject.aws.overrides["fis", "get-experiment"] = lambda *_: {
        "experiment": {"state": {"status": status, "reason": "a stop condition fired"}}}
    red(subject.run("ecs_task_kill"), f"experiment {status}: a stop condition fired")


def test_an_experiment_that_cannot_start_is_red():
    subject = lab()

    def refuse(*_command):
        raise RuntimeError("AccessDenied")

    subject.aws.overrides["fis", "start-experiment"] = refuse
    red(subject.run("ecs_task_kill"), "AccessDenied")


def test_a_lost_start_answer_is_asked_for_again_with_the_same_token():
    subject = lab()
    start, tokens = subject.aws.fis_start_experiment, []

    def lose_first_answer(*command):
        tokens.append(command[command.index("--client-token") + 1])
        if len(tokens) == 1:
            raise TimeoutError("no answer")
        return start({}, list(command[2:]))

    subject.aws.overrides["fis", "start-experiment"] = lose_first_answer
    assert subject.run("ecs_task_kill").overall == "pass"
    assert len(tokens) == 2 and len(set(tokens)) == 1


def test_a_hung_experiment_is_stopped_and_red():
    subject = lab()
    subject.aws.overrides["fis", "get-experiment"] = lambda *_: {
        "experiment": {"state": {"status": "stopped" if subject.aws.did("fis", "stop-experiment") else "running"}}}
    subject.aws.overrides["fis", "list-experiment-resolved-targets"] = lambda *_: {
        "resolvedTargets": [{"targetInformation": {"arn": task_arn(1)}}]}
    red(subject.run("ecs_task_kill"), "timed out waiting for the experiment to end")
    assert subject.aws.did("fis", "stop-experiment") == 1


def test_a_target_outside_the_install_stops_the_experiment():
    subject = lab()
    subject.aws.overrides["fis", "list-experiment-resolved-targets"] = lambda *_: {"resolvedTargets": [
        {"targetInformation": {"arn": f"arn:aws:ecs:us-east-1:{ACCOUNT}:task/somebody-else/{'f' * 32}"}}]}
    subject.aws.overrides["fis", "get-experiment"] = lambda *_: {
        "experiment": {"state": {"status": "stopped" if subject.aws.did("fis", "stop-experiment") else "running"}}}
    red(subject.run("ecs_task_kill"), "not known to be this install's")
    assert subject.aws.did("fis", "stop-experiment") == 1


def test_targets_are_not_listed_while_the_experiment_is_starting():
    subject = lab()
    listing, listed_in = subject.aws.fis_list_experiment_resolved_targets, []

    def noted(*_command):
        listed_in.append(subject.world.experiment["status"])
        return listing({}, [])

    subject.aws.overrides["fis", "list-experiment-resolved-targets"] = noted
    assert subject.run("ecs_task_kill").overall == "pass"
    assert listed_in and "initiating" not in listed_in


def _refuse_listing(subject: Lab, states: list[str]) -> None:
    """The experiment reports these states in turn, and the listing is refused throughout."""
    def refuse(*_command):
        raise AwsCommandError("aws fis list failed (ValidationException): not resolved", "ValidationException")

    def state(*_command):
        stopped = subject.aws.did("fis", "stop-experiment")
        status = "stopped" if stopped else states.pop(0) if len(states) > 1 else states[0]
        return {"experiment": {"state": {"status": status}}}

    subject.aws.overrides["fis", "list-experiment-resolved-targets"] = refuse
    subject.aws.overrides["fis", "get-experiment"] = state


def test_a_listing_refused_as_the_experiment_is_still_starting_is_asked_again():
    subject = lab()
    _refuse_listing(subject, ["initiating", "running", "initiating", "initiating", "running"])
    red(subject.run("ecs_task_kill"), "not resolved; the experiment was running 15 s after its start")
    assert subject.aws.did("fis", "list-experiment-resolved-targets") == 2
    assert subject.aws.did("fis", "stop-experiment") == 1


@pytest.mark.parametrize("status", ["pending", "initiating"])
def test_an_experiment_that_never_leaves_its_start_is_stopped_and_red(status):
    subject = lab()
    _refuse_listing(subject, [status])
    red(subject.run("ecs_task_kill"), f"timed out waiting for the experiment to start; the experiment was {status} 18")
    assert subject.aws.did("fis", "list-experiment-resolved-targets") == 0
    assert subject.aws.did("fis", "stop-experiment") == 1


def test_another_listing_error_stops_the_experiment():
    subject = lab()

    def deny(*_command):
        raise AwsCommandError("aws fis list failed (AccessDeniedException)", "AccessDeniedException")

    subject.aws.overrides["fis", "list-experiment-resolved-targets"] = deny
    red(subject.run("ecs_task_kill"), "AccessDeniedException")
    assert subject.aws.did("fis", "list-experiment-resolved-targets") == 1
    assert subject.aws.did("fis", "stop-experiment") == 1


def test_only_an_unresolved_listing_is_asked_again():
    subject = lab()
    _refuse_listing(subject, ["running", "initiating"])

    def deny(*_command):
        raise AwsCommandError("aws fis list failed (AccessDeniedException)", "AccessDeniedException")

    subject.aws.overrides["fis", "list-experiment-resolved-targets"] = deny
    red(subject.run("ecs_task_kill"), "AccessDeniedException")
    assert subject.aws.did("fis", "list-experiment-resolved-targets") == 1


def test_an_experiment_that_fails_as_its_targets_are_listed_gives_its_own_reason():
    subject = lab()
    _refuse_listing(subject, ["running", "failed"])
    red(subject.run("ecs_task_kill"), "experiment failed: no reason given")


@pytest.mark.parametrize("error", [AwsCommandError("throttled", "ThrottlingException"), TimeoutError("no answer")])
def test_an_experiment_whose_state_cannot_be_read_is_still_stopped(error):
    subject = lab()

    def unreadable(*_command):
        raise error

    subject.aws.overrides["fis", "get-experiment"] = unreadable
    red(subject.run("ecs_task_kill"), f"{error}; the experiment was in an unknown state")
    assert subject.aws.did("fis", "stop-experiment") == 1


def test_a_target_in_an_unknown_form_is_red_and_its_form_is_recorded():
    subject = lab()
    subject.aws.overrides["fis", "list-experiment-resolved-targets"] = lambda *_: {"resolvedTargets": [
        {"resourceType": "aws:ecs:task", "targetInformation": {"taskId": "f" * 32, "task": f"arn:aws:ecs:us-east-1:{ACCOUNT}:task/x", "user": "ops@example.invalid"}}]}
    summary = subject.run("ecs_task_kill")
    red(summary, '"targetInformation": {"task": "<ecs task/*>", "taskId": "<redacted>", "user": "<redacted>"}')
    assert ACCOUNT not in summary.results[0].error


@pytest.mark.parametrize("count", [0, 2])
def test_an_experiment_must_name_exactly_one_target(count):
    subject = lab()
    subject.aws.overrides["fis", "list-experiment-resolved-targets"] = lambda *_: {
        "resolvedTargets": [{"targetInformation": {"arn": task_arn(1)}}] * count}
    red(subject.run("ecs_task_kill"), f"resolved {count} targets instead of one")


def test_a_task_of_another_service_in_the_same_cluster_is_red():
    subject = lab()
    subject.aws.overrides["fis", "list-experiment-resolved-targets"] = lambda *_: {
        "resolvedTargets": [{"targetInformation": {"arn": task_arn(99)}}]}
    red(subject.run("ecs_task_kill"), "not one of the service's own tasks")


@pytest.mark.parametrize("alarm", [STOP_ALARM, ALARMS["OpsAlarmTarget5xx"]])
@pytest.mark.parametrize("state", ["ALARM", "INSUFFICIENT_DATA"])
def test_nothing_starts_unless_every_stop_alarm_is_ok(alarm, state):
    subject = lab()
    subject.world.alarms[alarm] = state
    expected = f"stop alarms are not OK: {alarm} is {state}" if alarm == STOP_ALARM else "waiting for the install to be healthy"
    red(subject.run("ecs_task_kill"), expected)
    assert subject.aws.did("fis", "start-experiment") == 0


def bend(template: dict, path: tuple[str, ...], value: object) -> dict:
    *parents, last = path
    place = template
    for key in parents:
        place = place[key]
    place[last] = value
    return template


@pytest.mark.parametrize(("path", "value"), [
    (("targets", "target", "filters"), []),
    (("targets", "target", "filters"), [{"path": "Group", "values": ["service:server", "service:other"]}]),
    (("targets", "target", "filters"), [
        {"path": "Group", "values": ["service:other"]}, *fis_template("ecs_task_kill", STANDARD)["targets"]["target"]["filters"]]),
    (("targets", "target", "resourceType"), "aws:rds:db"),
    (("targets", "target", "resourceArns"), ["arn:aws:ecs:us-east-1:000000000000:task/x/y"]),
    (("targets", "second"), {"resourceTags": {"HonuaGate": "true"}, "selectionMode": "COUNT(1)"}),
    (("targets", "target", "selectionMode"), "ALL"),
    (("roleArn",), "arn:aws:iam::000000000000:role/administrator"),
    (("experimentOptions", "accountTargeting"), "multi-account"),
    (("experimentOptions", "emptyTargetResolutionMode"), "skip"),
    (("stopConditions",), [{"source": "aws:cloudwatch:alarm", "value": "arn:aws:cloudwatch:x:1:alarm:unrelated"}]),
])
def test_a_template_that_could_reach_further_never_starts(path, value):
    subject = lab()
    template = bend(fis_template("ecs_task_kill", STANDARD), path, value)
    subject.aws.overrides["fis", "get-experiment-template"] = lambda *_: {"experimentTemplate": template}
    assert subject.run("ecs_task_kill").overall == "fail"
    assert subject.aws.did("fis", "start-experiment") == 0


def test_a_bad_release_that_completes_is_red():
    subject = lab()
    subject.aws.updates._roll_back = lambda *_: setattr(subject.world, "status", "UPDATE_COMPLETE")
    red(subject.run("bad_image_deploy"), "ended UPDATE_COMPLETE")


def test_a_bad_release_that_never_reached_ecs_is_red():
    subject = lab()
    subject.aws.overrides["ecs", "list-service-deployments"] = lambda *_: {"serviceDeployments": []}
    red(subject.run("bad_config_push"), "before the bad release reached ECS")


def test_a_second_release_during_a_bad_release_is_red():
    subject = lab()
    subject.world.time.after(80, lambda: subject.world.deploy(99, "SUCCESSFUL"))
    roll_back = subject.aws.updates._roll_back

    def with_another_release(prior, finding):
        subject.world.deploy(98, "ROLLBACK_SUCCESSFUL")
        roll_back(prior, finding)

    subject.aws.updates._roll_back = with_another_release
    red(subject.run("bad_image_deploy"), "another release ran during this update")


def test_the_bake_case_undoes_the_release_through_its_rollback_triggers():
    subject = lab()
    summary = subject.run("bake_time_synthetic_probe")
    assert summary.results[0].status is OutcomeStatus.PASS
    assert summary.results[0].notes["rollbackTriggers"] == {
        "alarms": ["OpsAlarmTarget5xx", "OpsAlarmEdge5xx"], "monitoringMinutes": 10}
    watched = [item["Arn"].rsplit("-ops-", 1)[-1] for item in subject.world.rollback["RollbackTriggers"]]
    assert (watched, subject.world.rollback["MonitoringTimeInMinutes"]) == (["Target5xx", "Edge5xx"], 10)


def test_the_bake_case_is_red_when_no_alarm_fires():
    subject = lab()
    subject.world.raise_alarm = lambda _alarm: None
    red(subject.run("bake_time_synthetic_probe"), "release alarms fired 0 times")


def test_a_failover_that_changes_no_zone_is_red():
    subject = lab(HA)
    subject.world.zones = ("us-east-1a", "us-east-1a")
    red(subject.run("database_failover"), "did not change zones")


def test_a_reboot_without_a_reported_failover_is_red():
    subject = lab(HA)
    subject.aws.overrides["rds", "describe-events"] = lambda *_: {"Events": []}
    red(subject.run("database_failover"), "timed out waiting for the install to recover")


@pytest.mark.parametrize("case_id", ["upgrade_good_config", "upgrade_good_image"])
def test_a_planned_change_that_interrupts_the_service_is_red(case_id):
    subject = lab()
    outage(subject, 40, 50)
    red(subject.run(case_id), "writes failed during the change")


def test_an_install_that_breaks_again_after_it_recovered_is_red():
    subject = lab()
    outage(subject, 150, 100)
    red(subject.run("ecs_task_kill"), "broke again after it recovered")


def test_counts_that_lag_behind_a_stopped_task_are_not_a_recovery():
    subject = lab(HA)
    subject.world.recovers = False
    subject.aws.overrides["ecs", "describe-services"] = lambda *_: {"services": [{
        **subject.aws.ecs_describe_services({}, [])["services"][0], "runningCount": 2}]}
    subject.aws.overrides["elbv2", "describe-target-health"] = lambda *_: {
        "TargetHealthDescriptions": [{"TargetHealth": {"State": "healthy"}}] * 2}
    red(subject.run("ecs_task_kill"), "timed out waiting for the install to recover")


def test_an_unrelated_entry_is_red_beside_an_expected_one():
    subject = lab(HA)
    subject.world.time.after(60, lambda: subject.world.find("gp-queue-depth"))
    red(subject.run("database_failover"), "unexpected ops-inbox entries: gp-queue-depth")


def test_an_entry_detected_outside_every_case_is_red():
    subject = lab()
    submit = subject.service._import

    def import_and_report(options):
        subject.world.find("gp-queue-depth")
        return submit(options)

    subject.service._import = import_and_report
    red(subject.run("ecs_task_kill"), "outside every case: gp-queue-depth")


def test_an_entry_and_outage_while_slow_evidence_is_gathered_are_red():
    subject = lab(HA)
    finish = subject.world.finish_failover

    def finish_then_break():
        finish()
        subject.world.time.after(60, lambda: subject.world.find("ecs-task-oom"))
        outage(subject, 60, 140)

    subject.world.finish_failover = finish_then_break
    red(subject.run("database_failover"), "broke again after it recovered")


def test_a_long_outage_between_two_cases_is_red(monkeypatch):
    subject = lab()
    clean_up = CaseRunner._clean_up

    def clean_up_then_break(runner):
        monkeypatch.setattr(CaseRunner, "_clean_up", clean_up)
        tasks, subject.world.tasks = subject.world.tasks, []
        subject.world.time.after(900, lambda: setattr(subject.world, "tasks", tasks))
        return clean_up(runner)

    monkeypatch.setattr(CaseRunner, "_clean_up", clean_up_then_break)
    red(subject.run("ecs_task_kill", "expired_credential"), "outside every case")


def test_a_nine_second_gap_during_a_planned_change_is_red():
    subject = lab()
    execute = subject.aws.updates.execute

    def execute_then_break(name):
        execute(name)
        outage(subject, 21, 9)

    subject.aws.updates.execute = execute_then_break
    red(subject.run("upgrade_good_config"), "writes failed during the change")


def test_a_task_added_by_automatic_scaling_is_no_broken_recovery():
    subject = lab()
    subject.world.time.after(270, lambda: setattr(subject.world, "desired", 2))
    subject.world.time.after(330, subject.world.start_task)
    assert subject.run("ecs_task_kill").overall == "pass"


def test_one_error_answer_during_a_planned_change_is_red():
    subject = lab()
    subject.world.time.after(40, lambda: setattr(subject.world, "fault", "ServeErrors"))
    subject.world.time.after(44, lambda: setattr(subject.world, "fault", ""))
    red(subject.run("upgrade_good_config"), "writes failed during the change")


def test_a_probe_write_without_a_feature_id_is_a_failed_write():
    api = SimpleNamespace(request=lambda *_args, **_options: {})
    layer = ProbeLayer(api, "probe")
    with pytest.raises(ServiceError) as refused:
        layer._write("record", {"probeId": "p", "writtenAt": "now"})
    assert refused.value.status == 201


def test_a_task_lost_and_replaced_before_the_last_look_is_red():
    subject = lab(HA)

    def lose_a_task():
        lost = subject.world.tasks.pop()
        subject.world.time.after(30, lambda: subject.world.tasks.append(lost))

    subject.world.time.after(200, lose_a_task)
    red(subject.run("ecs_task_kill"), "broke again after it recovered")


def test_reading_the_writes_back_ends_with_the_run():
    expired = Deadline.after(Clock(monotonic=lambda: 10.0), 0)
    probe = DataProbe("probe", SimpleNamespace(write_record=lambda *_: None, read_record=lambda *_: None))
    probe.write("now")
    with pytest.raises(StepTimeout):
        probe.verify("now", lambda: expired.require_time("reading the writes back"))


def test_an_import_that_does_not_name_its_connection_is_refused():
    with pytest.raises(ServiceError):
        imported_table({"connectionId": None, "schema": "public", "physicalTableName": "t"})


def test_a_second_lost_task_is_red_even_while_writes_succeed():
    subject = lab(HA)

    def lose_a_task():
        lost = subject.world.tasks.pop()
        subject.world.time.after(280, lambda: subject.world.tasks.append(lost))

    subject.world.time.after(200, lose_a_task)
    red(subject.run("ecs_task_kill"), "broke again after it recovered")


def test_an_upgrade_to_the_running_image_proves_nothing():
    subject = lab()
    subject.world.image = "another-name@" + GOOD_IMAGE.rpartition("@")[2]
    red(subject.run("upgrade_good_image"), "nothing to upgrade")


def test_a_missing_inbox_entry_is_red():
    subject = lab(HA)
    subject.world.find = lambda _rule, **_facts: None
    red(subject.run("database_failover"), "missing expected ops-inbox entry 'rds-failover'")


@pytest.mark.parametrize("case_id", ["bad_config_push", "bad_image_deploy", "upgrade_bad_config", "upgrade_bad_image"])
@pytest.mark.parametrize(("same_entry", "overall"), [(True, "pass"), (False, "fail")])
def test_an_undone_release_is_one_entry_whose_title_may_change(case_id, same_entry, overall):
    rule = "ecs-deployment-failed"
    subject = lab(HA)
    report = subject.world.find

    def report_and_follow_up(reported, **facts):
        report(reported, **facts)
        if reported == rule:
            entry = subject.world.findings[-1]
            follow_up = {**entry, "title": "It is over"} | ({} if same_entry else {"id": f"{rule}-{'f' * 32}"})
            subject.world.time.after(60, lambda: subject.world.findings.append(follow_up))

    subject.world.find = report_and_follow_up
    summary = subject.run(case_id)
    assert summary.overall == overall
    if not same_entry:
        red(summary, f"2 ops-inbox entries '{rule}' for one fault")


def test_an_unexpected_inbox_entry_is_red():
    subject = lab()
    subject.world.time.after(100, lambda: subject.world.find("job-failed"))
    red(subject.run("ecs_task_kill"), "unexpected ops-inbox entries: job-failed")


def test_a_revoked_key_that_still_works_is_red():
    subject = lab()
    subject.service._revoke = lambda _key: Answer(200, {})
    red(subject.run("expired_credential"), "revoked key")


def test_the_new_password_is_never_part_of_a_command():
    subject = lab()
    assert subject.run("expired_credential").overall == "pass"
    [stored] = [call for call in subject.world.calls if call[1] == "put-secret-value"]
    assert stored[-1].startswith("file://") and "password" not in " ".join(stored).lower().replace("credentials", "")


def test_the_probe_layer_is_removed_after_the_database_password_changed():
    subject = lab()
    assert subject.run("expired_credential").overall == "pass"
    assert subject.world.database_password
    assert (subject.service.tables, subject.service.services) == ({}, {})


def test_a_server_without_a_route_to_delete_tables_is_red_and_names_the_probe_table():
    subject = lab()
    subject.service.lacks_table_delete = True
    summary = subject.run("ecs_task_kill")
    [table] = subject.service.tables
    red(summary, f"the server image has no route to delete imported tables, so public.{table} was left behind")
    assert summary.counts["pass"] == 1 and subject.service.services == {}


def test_a_probe_table_that_is_already_gone_is_not_a_missing_route():
    subject = lab()
    subject.world.time.after(100, subject.service.tables.clear)
    summary = subject.run("ecs_task_kill")
    red(summary, "answered 404")
    assert "has no route" not in "; ".join(summary.reasons)


def test_a_failed_clean_up_turns_a_passing_run_red():
    subject = lab()
    subject.service.refuse_removal = True
    summary = subject.run("ecs_task_kill")
    red(summary, "the probe layer was left behind")
    assert summary.counts["pass"] == 1


def test_a_run_out_of_time_is_red_for_the_cases_it_never_started():
    subject = lab()
    subject.minutes = 37
    summary = subject.run("ecs_task_kill", "expired_credential")
    red(summary, "no time was left to start expired_credential")
    assert summary.executed_count == 1


def test_an_unhealthy_install_gets_no_fault():
    subject = lab()
    subject.world.desired = 2
    red(subject.run("ecs_task_kill"), "waiting for the install to be healthy")
    assert subject.aws.did("fis", "start-experiment") == 0


def test_only_changes_between_injection_and_recovery_count_as_operator_actions():
    world = World()
    recorded = RecordedAws(lambda *_: {}, world.time.clock())
    for operation in ("start-experiment", "describe-services", "update-service", "stop-experiment"):
        world.time.advance(10)
        recorded("service", operation)
    assert recorded.changes_between(10, 30) == ["service:update-service"]
