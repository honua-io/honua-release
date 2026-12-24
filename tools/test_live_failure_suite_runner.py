"""Runs the whole suite loop against an in-memory install: the good path, and every way it must end red."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from launch_stack_aws import AwsCommandError
from tools.live_failure_fake_service import CANCELLED, OPERATOR_KEY, FakeService
from tools.live_failure_fakes import (
    ACCOUNT,
    ALARMS,
    BAD_IMAGE,
    GOOD_IMAGE,
    STACK_NAME,
    STOP_ALARM,
    FakeAws,
    World,
    fis_template,
    task_arn,
)
from tools.live_failure_suite import CASES, StackVariant, evaluate_suite, resolve_cases, worker_job
from tools.live_failure_suite.assertions import DataProbe
from tools.live_failure_suite.aws_calls import RecordedAws
from tools.live_failure_suite.injectors import TargetContext
from tools.live_failure_suite.live import LiveInputs, run_live
from tools.live_failure_suite.models import OutcomeStatus, SuiteSummary
from tools.live_failure_suite.probe_layer import ProbeLayer, imported_table
from tools.live_failure_suite.service_api import ServiceError
from tools.live_failure_suite.suite_runner import CaseRunner
from tools.live_failure_suite.waiting import Clock, Deadline, StepTimeout

HA = StackVariant.HIGH_AVAILABILITY
STANDARD = StackVariant.STANDARD


@pytest.fixture(autouse=True)
def small_import(monkeypatch):
    monkeypatch.setattr(worker_job, "JOB_ROWS", 1000)


@dataclass
class Lab:
    world: World
    aws: FakeAws
    service: FakeService
    minutes: float = 600

    def run(self, *case_ids: str) -> SuiteSummary:
        cases = resolve_cases("custom", ",".join(case_ids))
        context = TargetContext(
            stack_name=STACK_NAME, region="us-east-1", stack_variant=self.world.variant,
            good_image_uri=GOOD_IMAGE, bad_image_uri=BAD_IMAGE, client_token="run-1")
        run = run_live(cases, context, LiveInputs(
            aws=self.aws, send=self.service.send, api_key=OPERATOR_KEY, minutes=self.minutes,
            clock=self.world.time.clock()))
        return evaluate_suite(cases, run.observations, run.problems)


def lab(variant: StackVariant = STANDARD) -> Lab:
    world = World(variant=variant)
    return Lab(world, FakeAws(world), FakeService(world))


def red(summary: SuiteSummary, expected: str) -> None:
    said = "; ".join([*summary.reasons, *(item.error for item in summary.results)])
    assert (summary.overall, summary.exit_code) == ("fail", 1)
    assert expected in said, said


def test_every_case_runs_and_the_suite_passes_on_an_install_that_recovers():
    subject = lab(HA)
    summary = subject.run(*CASES)
    assert summary.reasons == (), [(item.case_id, item.error) for item in summary.results if item.error]
    assert summary.executed_count == summary.planned_count == len(CASES) == 11
    assert {item.case_id for item in summary.results if item.status is OutcomeStatus.EXPECTED_FAIL} == {
        "bad_config_push", "bad_image_deploy", "upgrade_bad_image", "upgrade_bad_config"}


@pytest.mark.parametrize("case_id", sorted(set(CASES) - {"database_failover"}))
def test_each_case_also_runs_alone_on_a_standard_install(case_id):
    assert lab().run(case_id).overall == "pass"


def test_recovery_is_measured_from_the_fault_not_from_the_end_of_the_experiment():
    [result] = lab().run("ecs_task_kill").results
    assert 75 <= result.recovery_seconds <= 95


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
    red(subject.run("ecs_task_kill"), "not resolved; the experiment was running 16 s after its start")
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


def test_a_change_set_that_touches_more_than_the_install_is_discarded():
    subject = lab()
    subject.aws.overrides["cloudformation", "describe-change-set"] = lambda *_: {
        "Status": "CREATE_COMPLETE", "Changes": [{"ResourceChange": {
            "LogicalResourceId": "LaunchStack", "Action": "Modify", "Replacement": "True"}}]}
    red(subject.run("upgrade_good_config"), "does more than update the install in place")
    assert subject.aws.did("cloudformation", "execute-change-set") == 0
    assert subject.aws.did("cloudformation", "delete-change-set") == 1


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
    [result] = subject.run("bake_time_synthetic_probe").results
    assert result.status is OutcomeStatus.PASS
    watched = [item["Arn"].rsplit("-ops-", 1)[-1] for item in subject.world.rollback["RollbackTriggers"]]
    assert (watched, subject.world.rollback["MonitoringTimeInMinutes"]) == (["Target5xx", "Edge5xx"], 10)


def test_the_bake_case_is_red_when_no_alarm_fires():
    subject = lab()
    subject.world.raise_alarm = lambda _alarm: None
    red(subject.run("bake_time_synthetic_probe"), "release alarms fired 0 times")


def test_other_updates_clear_the_rollback_triggers_of_the_bake_case():
    subject = lab()
    subject.run("bake_time_synthetic_probe", "upgrade_good_config")
    assert subject.world.rollback == {"RollbackTriggers": [], "MonitoringTimeInMinutes": 0}


def test_a_failover_that_changes_no_zone_is_red():
    subject = lab(HA)
    subject.world.zones = ("us-east-1a", "us-east-1a")
    red(subject.run("database_failover"), "did not change zones")


def test_a_reboot_without_a_reported_failover_is_red():
    subject = lab(HA)
    subject.aws.overrides["rds", "describe-events"] = lambda *_: {"Events": []}
    red(subject.run("database_failover"), "timed out waiting for the install to recover")


def outage(subject: Lab, starts: float, seconds: float) -> None:
    subject.world.time.after(starts, lambda: setattr(subject.world, "reachable", False))
    subject.world.time.after(starts + seconds, lambda: setattr(subject.world, "reachable", True))


@pytest.mark.parametrize("case_id", ["upgrade_good_config", "upgrade_good_image", "expired_credential"])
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
    subject.world.time.after(1, lambda: subject.world.find("gp-queue-depth"))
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
    red(subject.run("expired_credential"), "writes failed during the change")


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


def test_a_failed_import_that_nobody_is_told_about_is_red():
    subject = lab()
    subject.world.find = lambda _rule: None
    red(subject.run("worker_killed_mid_job"), "does not report a failed job")


def test_a_missing_inbox_entry_is_red():
    subject = lab(HA)
    subject.world.find = lambda _rule: None
    red(subject.run("database_failover"), "missing expected ops-inbox entry 'rds-failover'")


def test_an_unexpected_inbox_entry_is_red():
    subject = lab()
    subject.world.time.after(100, lambda: subject.world.find("job-failed"))
    red(subject.run("ecs_task_kill"), "unexpected ops-inbox entries: job-failed")


@pytest.mark.parametrize("outcome", [2, 3, 4])
def test_an_interrupted_import_may_finish_or_fail_cleanly(outcome):
    subject = lab()
    subject.service.interrupted_outcome = outcome
    assert subject.run("worker_killed_mid_job").overall == "pass"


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


def test_a_revoked_key_that_still_works_is_red():
    subject = lab()
    subject.service._revoke = lambda _key: {}
    red(subject.run("expired_credential"), "revoked key")


def test_the_new_password_is_never_part_of_a_command():
    subject = lab()
    assert subject.run("expired_credential").overall == "pass"
    [stored] = [call for call in subject.world.calls if call[1] == "put-secret-value"]
    assert stored[-1].startswith("file://") and "password" not in " ".join(stored).lower().replace("credentials", "")


def test_a_failed_clean_up_turns_a_passing_run_red():
    subject = lab()
    subject.service.refuse_removal = True
    summary = subject.run("ecs_task_kill")
    red(summary, "the probe layer was left behind")
    assert summary.counts["pass"] == 1


def test_a_run_out_of_time_is_red_for_the_cases_it_never_started():
    subject = lab()
    subject.minutes = 27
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
