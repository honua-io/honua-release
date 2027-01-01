"""The server is killed without warning during an import: what makes the case green, and everything that must not."""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path
import re

import pytest

from cfn_template import parse_template_body
import live_failure_stack
from runs_itself_install import InstallConfig
from tools.live_failure_fake_service import (
    CANCELLED, COMPLETED, FAILED, IMPORTS_PER_TASK, USUAL_IMPORT_ROWS, worker_name)
from tools.live_failure_fakes import RUN_ID, STACK_ID, STACK_NAME, START, FakeAws, World, fis_template
from tools.live_failure_lab import HARD_KILL, STANDARD, Lab, lab, red, small_import  # noqa: F401
from tools.live_failure_suite import resolve_cases
from tools.live_failure_suite.cases import CASES
from tools.live_failure_suite.hard_kill import kill_problems
from tools.live_failure_suite.injectors import InjectionGuardError
from tools.live_failure_suite.server_log import refused_actions

CASE = "worker_killed_without_warning"
# Long enough to be running when the experiment starts, and over before the server dies.
SHARE_DONE_AT_THE_KILL = 0.06
EXPERIMENT = Path(__file__).parent / "live_failure_suite/hard-kill-experiment.yaml"
KILLED = {"stopCode": "EssentialContainerExited", "containers": [
    {"name": "fault-agent", "exitCode": 143}, {"name": "honua", "exitCode": 137}]}


@pytest.fixture
def subject() -> Lab:
    made = lab(HARD_KILL)
    made.service.interrupted_outcome = COMPLETED
    return made


def test_an_import_that_another_task_finishes_is_green(subject):
    summary = subject.run(CASE)
    assert summary.overall == "pass", summary.reasons
    [result] = json.loads(json.dumps(summary.to_dict()))["cases"]
    assert "EXP" in json.dumps(result) and '"exitCode": 137' in json.dumps(result)
    assert (subject.service.tables, subject.service.services) == ({}, {})


@pytest.mark.parametrize("outcome", [FAILED, CANCELLED])
def test_an_import_that_does_not_finish_is_red(subject, outcome):
    subject.service.interrupted_outcome = outcome
    red(subject.run(CASE), "0 of 2 interrupted imports finished")


def test_an_import_that_finishes_too_late_is_red(subject):
    subject.service.rows_per_second /= 100
    assert subject.run(CASE).overall == "fail"


def test_an_import_that_finishes_after_the_time_limit_is_red(subject):
    """Another task takes the import over in time, but that is not yet the end of the loss."""
    subject.service.rows_per_second = USUAL_IMPORT_ROWS / (CASES[CASE].pass_rule.max_recovery_seconds * 1.5)
    summary = subject.run(CASE)
    red(summary, "RTO exceeded")
    assert "0 of 2 interrupted imports finished" not in " ".join(summary.reasons)


@pytest.fixture
def two_tasks(subject) -> Lab:
    """The second task answers every write, so no failed write shows when the first was killed."""
    subject.world.desired = 2
    subject.world.start_task()
    return subject


def finish_after(subject: Lab, import_seconds: float, report_seconds: float) -> None:
    """Every import takes this long, and AWS reports the end of the kill this much later than it was."""
    subject.service.rows_per_second = USUAL_IMPORT_ROWS / import_seconds
    read = subject.aws.fis_get_experiment

    def answer_late(*_command):
        found = read({}, [])
        action = found["experiment"]["actions"]["action"]
        if "endTime" in action:
            action["endTime"] = (dt.datetime.fromisoformat(action["endTime"]) + dt.timedelta(seconds=report_seconds)).isoformat()
        return found

    subject.aws.overrides["fis", "get-experiment"] = answer_late


@pytest.mark.parametrize("import_seconds, report_seconds", [(500, 120), (500, 200), (600, 200)])
def test_a_late_report_of_the_kill_does_not_shorten_the_recovery(two_tasks, import_seconds, report_seconds):
    finish_after(two_tasks, import_seconds, report_seconds)
    summary = two_tasks.run(CASE)
    red(summary, "RTO exceeded")
    assert summary.results[0].recovery_seconds >= import_seconds


def test_a_recovery_in_time_is_judged_from_the_stop_of_the_task(two_tasks):
    finish_after(two_tasks, 380, 120)
    summary = two_tasks.run(CASE)
    assert summary.overall == "pass", summary.reasons
    assert summary.results[0].recovery_clock["judgedFrom"] == "the moment ECS began to stop the killed task"


def test_a_kill_without_a_time_is_judged_from_the_request(two_tasks):
    describe = two_tasks.aws.ecs_describe_tasks

    def without_stop_time(*command):
        found = describe({}, list(command[2:]))
        return {**found, "tasks": [{**task, "stoppingAt": None} for task in found["tasks"]]}

    two_tasks.aws.overrides["ecs", "describe-tasks"] = without_stop_time
    summary = two_tasks.run(CASE)
    clock = summary.results[0].recovery_clock
    assert summary.overall == "fail" and clock["judgedFrom"].startswith("the request for the experiment")


@pytest.mark.parametrize("event", [
    {"phase": "queued"}, {"phase": None}, {"timestamp": None}, {"metadata": None},
    {"metadata": {"worker.id": worker_name("another task")}}], ids=["other", "none", "no-time", "no-worker", "other-worker"])
def test_a_lost_worker_that_no_operator_can_read_about_is_red(subject, event):
    subject.service.lost_attempt_changes = event
    red(subject.run(CASE), "0 of 2 interrupted imports have an event")


@pytest.mark.parametrize("seconds, verdict", [(-3, "fail"), (0, "pass")])
def test_an_attempt_that_was_lost_before_the_kill_does_not_count(subject, monkeypatch, seconds, verdict):
    kill = subject.aws._kill_server

    def kill_and_date_the_loss():
        kill()
        lost_at = subject.world.time.utc() + dt.timedelta(seconds=seconds)
        subject.service.lost_attempt_changes = {"timestamp": lost_at.isoformat()}

    monkeypatch.setattr(subject.aws, "_kill_server", kill_and_date_the_loss)
    assert subject.run(CASE).overall == verdict


def test_every_interrupted_import_needs_its_own_event(subject, monkeypatch):
    answer = subject.service._diagnostics
    monkeypatch.setattr(subject.service, "_diagnostics", lambda job_id, options: answer(
        job_id if job_id == max(subject.service.lost_attempts, default=job_id) else "unknown", options))
    red(subject.run(CASE), "1 of 2 interrupted imports have an event")


def test_a_lost_worker_is_found_behind_many_later_events(subject):
    subject.service.events_after_a_loss = 200
    assert subject.run(CASE).overall == "pass"


def test_imports_that_all_finished_before_the_kill_are_followed_by_bigger_ones(subject, monkeypatch):
    usual = subject.service._duration
    monkeypatch.setattr(subject.service, "_duration", lambda job: usual(job) * (
        SHARE_DONE_AT_THE_KILL if job.rows == USUAL_IMPORT_ROWS else 0.5))
    summary = subject.run(CASE)
    assert summary.overall == "pass", summary.reasons
    assert subject.aws.did("fis", "start-experiment") == 2


def test_one_finished_import_of_two_is_not_enough(subject, monkeypatch):
    advance = subject.service._advance

    def fail_the_second(job):
        subject.service.interrupted_outcome = FAILED if job is list(subject.service.jobs.values())[-1] else COMPLETED
        advance(job)

    monkeypatch.setattr(subject.service, "_advance", fail_the_second)
    red(subject.run(CASE), "1 of 2 interrupted imports finished")


def test_an_import_that_finished_before_the_kill_needs_no_event(subject, monkeypatch):
    usual = subject.service._duration
    monkeypatch.setattr(subject.service, "_duration", lambda job: usual(job) * (
        SHARE_DONE_AT_THE_KILL if list(subject.service.jobs.values()).index(job) % IMPORTS_PER_TASK else 1))
    summary = subject.run(CASE)
    assert summary.overall == "pass", summary.reasons
    assert len(subject.service.lost_attempts) == 1


def test_a_registration_that_stays_is_red(subject):
    subject.aws.agent_cleans_up = [subject.aws.activated]
    red(subject.run(CASE), "left behind: managed node mi-")


def test_an_activation_that_stays_is_red(subject):
    subject.aws.agent_cleans_up = [subject.aws.registered]
    red(subject.run(CASE), "left behind: activation act-")


def test_a_run_without_the_record_of_its_install_is_red(subject):
    subject.fault_agent = None
    red(subject.run(CASE), "no record of its fault agent")


def test_nothing_is_killed_before_every_agent_has_registered(subject):
    subject.aws.agents_register = False
    red(subject.run(CASE), "the agent of every task to register")
    assert not subject.aws.did("fis", "start-experiment")


@pytest.mark.parametrize("activation", [
    {"RegistrationLimit": 2}, {"ExpirationDate": (START + dt.timedelta(seconds=601)).isoformat()},
    {"ExpirationDate": (START - dt.timedelta(seconds=1)).isoformat()}, {"ExpirationDate": None}, {"Tags": []}])
def test_nothing_is_killed_while_an_activation_could_register_more(subject, activation):
    subject.aws.activation = activation
    red(subject.run(CASE), "allows more than one node or more than 10 minutes")
    assert not subject.aws.did("fis", "start-experiment")


@pytest.mark.parametrize("position", [0, 1])
def test_the_activation_of_every_task_is_judged(two_tasks, position):
    listed = two_tasks.aws.ssm_describe_activations

    def widen_one(*_command):
        found = listed({}, [])
        found["ActivationList"][position]["RegistrationLimit"] = 2
        return found

    two_tasks.aws.overrides["ssm", "describe-activations"] = widen_one
    red(two_tasks.run(CASE), "allows more than one node or more than 10 minutes")
    assert not two_tasks.aws.did("fis", "start-experiment")


@pytest.mark.parametrize("end, problem", [
    (({"exitCode": 0}, "EssentialContainerExited"), "exit code 0, not 137"),
    (({"exitCode": 143}, "EssentialContainerExited"), "exit code 143, not 137"),
    (({"exitCode": 137}, "UserInitiated"), "stopped with UserInitiated"),
    (({"exitCode": 137, "reason": "OutOfMemoryError: container killed due to memory usage"}, "EssentialContainerExited"),
     "ran out of memory")])
def test_any_other_end_of_the_server_is_red(subject, end, problem):
    subject.aws.killed_server, subject.aws.kill_stop_code = end
    red(subject.run(CASE), problem)


def test_the_end_of_another_container_does_not_count():
    assert kill_problems(KILLED) == []
    other = {"stopCode": KILLED["stopCode"], "containers": [
        {"name": "fault-agent", "exitCode": 137}, {"name": "honua", "exitCode": 0}]}
    assert kill_problems(other) == ["the server ended with exit code 0, not 137"]
    assert kill_problems({"stopCode": KILLED["stopCode"], "containers": other["containers"][:1]})


def test_what_aws_refuses_the_agent_is_not_counted_as_the_servers():
    refusal = "User: x is not authorized to perform: ssm:DeleteActivation"
    lines = [{"stream": stream, "line": refusal} for stream in ("fault-agent/fault-agent/1", "server/honua/1")]
    assert refused_actions(lines) == {"ssm:DeleteActivation": 1}


def test_the_experiment_gets_exactly_the_parameters_it_declares(tmp_path):
    config = InstallConfig(run_id=RUN_ID, attempt="1", image="x", cfn_role_arn="arn:aws:iam::000000000000:role/HonuaGateCfn",
                           admin_email="a@example.invalid", harness_dir=tmp_path, journal_dir=tmp_path)
    install = {"id": STACK_ID, "name": STACK_NAME, "variant": HARD_KILL.value}
    request = live_failure_stack.experiments_request(config, FakeAws(World(variant=HARD_KILL)), install)
    declared = parse_template_body(EXPERIMENT.read_text(encoding="utf-8"))["Parameters"]
    assert request.template == EXPERIMENT and set(request.parameters) == set(declared)
    assert all(re.search(declared[name]["AllowedPattern"], value) for name, value in request.parameters.items())


def test_the_case_runs_only_when_asked_for():
    assert [case.case_id for case in resolve_cases("hard-kill", "")] == [CASE]
    assert CASE not in {case.case_id for name in ("failure", "core") for case in resolve_cases(name, "")}


def resources() -> dict:
    return parse_template_body(EXPERIMENT.read_text(encoding="utf-8"))["Resources"]


def experiment() -> dict:
    [template] = [item for item in resources().values() if item["Type"] == "AWS::FIS::ExperimentTemplate"]
    return template["Properties"]


def test_the_published_experiment_is_the_one_the_suite_accepts():
    [action], [target] = experiment()["Actions"].values(), experiment()["Targets"].values()
    assert action["ActionId"] == CASES[CASE].injection.action_id
    assert action["Parameters"] == CASES[CASE].injection.parameters["action"]
    assert target["SelectionMode"] == "COUNT(1)" and target["ResourceType"] == "aws:ecs:task"
    assert target["ResourceTags"] == {
        "HonuaGate": "true", "honua:chaos-target": "true", "honua:stack-variant": "standard",
        "honua:stack-name": {"Ref": "TargetStackName"}}
    assert experiment()["Tags"]["honua:chaos-case"] == CASE


def test_the_role_of_the_experiment_reaches_only_this_install():
    role = resources()["FisExperimentRole"]["Properties"]
    assert role["PermissionsBoundary"] == {"Ref": "PermissionsBoundaryArn"}
    [statements] = [policy["PolicyDocument"]["Statement"] for policy in role["Policies"] if policy["PolicyName"] == "kill-the-server"]
    [send] = [item for item in statements if item["Sid"] == "SendToTasksOfThisInstall"]
    assert send["Condition"]["StringEquals"] == {
        "aws:ResourceTag/HonuaGate": "true", "aws:ResourceTag/honua:chaos-target": "true",
        "aws:ResourceTag/honua:stack-name": {"Ref": "TargetStackName"}}


@pytest.mark.parametrize("change, problem", [
    (lambda action, _: action["parameters"].update(signal="SIGTERM"), "does not send SIGKILL"),
    (lambda action, _: action["parameters"].pop("signal"), "does not send SIGKILL"),
    (lambda action, _: action["parameters"].update(processName="dotnet"), "does not send SIGKILL"),
    (lambda _, target: target.update(selectionMode="ALL"), "exactly one task"),
    (lambda _, target: target["resourceTags"].pop("HonuaGate"), ""),
    (lambda _, target: target["resourceTags"].pop("honua:chaos-target"), ""),
    (lambda _, target: target["resourceTags"].pop("honua:stack-name"), "")])
def test_the_suite_refuses_any_other_experiment(subject, change, problem):
    template = copy.deepcopy(fis_template(CASE, HARD_KILL))
    [action], [target] = template["actions"].values(), template["targets"].values()
    subject.aws.overrides["fis", "get-experiment-template"] = lambda *_: {"experimentTemplate": template}
    change(action, target)
    red(subject.run(CASE), problem)
    assert not subject.aws.did("fis", "start-experiment")


def test_the_case_does_not_run_on_an_ordinary_install():
    subject = lab(STANDARD)
    with pytest.raises(InjectionGuardError, match="requires stack variant 'hard-kill'"):
        subject.run(CASE)
    assert not subject.aws.did("fis", "start-experiment")
