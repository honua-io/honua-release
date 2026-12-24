"""What a run keeps of a case's evidence: every source, readable, without a secret, and also when a read fails."""

from __future__ import annotations

import datetime as dt
import json
import re

import pytest

from gate_stack_evidence import redacted
from launch_stack_aws import AwsCommandError
from live_failure_evidence import case_log
from native_ecs_attempt import RetryableStackRead
from tools.live_failure_fake_service import Answer
from tools.live_failure_fakes import ACCOUNT, INSTALL_RESOURCES, LOG_GROUP, START, FakeAws, Timeline, World, task_arn
from tools.live_failure_lab import HA, Lab, evidence_of, lab, red, refuse, refuse_the_log, small_import  # noqa: F401
from tools.live_failure_suite.evidence_reads import RETRY_SECONDS, with_one_retry
from tools.live_failure_suite.readable_names import ReadableNames
from tools.live_failure_suite.server_log import LINES_PER_PART, ServerLog
from tools.live_failure_suite.waiting import Deadline


def fail_first_alarm_read(subject: Lab, error: Exception) -> list[tuple[str, ...]]:
    """The first read of the alarms as evidence fails; returns every such read. Health checks name no alarm type."""
    answer, reads = subject.aws.cloudwatch_describe_alarms, []

    def once(*command):
        if "--alarm-types" in command:
            reads.append(command)
            if len(reads) == 1:
                raise error
        return answer({}, list(command[2:]))

    subject.aws.overrides["cloudwatch", "describe-alarms"] = once
    return reads


@pytest.mark.parametrize("error", [
    AwsCommandError("aws cloudwatch describe-alarms failed (ThrottlingException)", "ThrottlingException"),
    TimeoutError("aws cloudwatch describe-alarms timed out"),
    RetryableStackRead("aws cloudformation describe-stacks transient error (Throttling)")])
def test_a_read_that_fails_in_passing_is_made_once_more(error):
    subject = lab()
    reads = fail_first_alarm_read(subject, error)
    assert subject.run("upgrade_good_config").overall == "pass"
    assert len(reads) == 2


def test_a_refused_read_is_not_made_again():
    subject = lab()
    reads = fail_first_alarm_read(subject, AwsCommandError("refused (AccessDenied)", "AccessDenied"))
    red(subject.run("upgrade_good_config"), "not shown: no alarm (alarm): could not be read")
    assert len(reads) == 1


def test_a_read_is_not_repeated_when_the_run_has_no_time_for_it():
    calls, clock = [], Timeline().clock()

    def throttled():
        calls.append(clock.monotonic())
        raise AwsCommandError("throttled", "Throttling")

    for seconds, times in ((RETRY_SECONDS, 1), (RETRY_SECONDS + 1, 2)):
        calls.clear()
        with pytest.raises(AwsCommandError):
            with_one_retry(throttled, Deadline.after(clock, seconds))
        assert len(calls) == times


@pytest.mark.parametrize(("status", "overall"), [(503, "pass"), (429, "pass"), (403, "fail")])
def test_job_diagnostics_that_fail_in_passing_are_read_once_more(status, overall):
    subject = lab()
    send, failed = subject.service.send, []

    def once(method, url, **options):
        if url.endswith("/diagnostics") and not failed:
            failed.append(url)
            return Answer(status)
        return send(method, url, **options)

    subject.service.send = once
    assert subject.run("worker_killed_mid_job").overall == overall
    assert failed


def test_evidence_that_cannot_be_judged_is_kept_and_never_passes(tmp_path):
    subject = lab(HA)
    subject.evidence_dir = tmp_path
    subject.aws.overrides["rds", "describe-events"] = refuse("rds", "describe-events", "ThrottlingException")
    summary = subject.run("database_failover")
    red(summary, "the cause evidence was not collected")
    assert "cause_evidence" in summary.results[0].missing_assertions
    kept = kept_case(tmp_path, "database_failover")
    assert "ThrottlingException" in kept["notJudged"] and "causeEvidence" not in kept
    assert kept["sources"]["inbox"] and kept["sources"]["log"]


def kept_case(out, case_id: str) -> dict:
    return json.loads((out / "cases" / f"{case_id}-attempt-1.json").read_text(encoding="utf-8"))


def test_a_reader_sees_which_alarm_fired_and_that_the_undo_names_it(tmp_path):
    subject = lab()
    subject.evidence_dir = tmp_path
    evidence = evidence_of(subject, "bake_time_synthetic_probe")
    assert '"logicalId": "OpsAlarmTarget5xx"' in evidence["the alarm that fired in the bake window"]["held"]
    assert "in ALARM state: OpsAlarmTarget5xx" in evidence["the undo's reason, which names that alarm"]["held"]
    kept = kept_case(tmp_path, "bake_time_synthetic_probe")
    assert {fact["logicalId"] for fact in kept["sources"]["alarm"]} == {"OpsAlarmTarget5xx"}
    assert "in ALARM state: OpsAlarmTarget5xx" in json.dumps(kept["sources"]["stack-event"])


def test_a_reader_can_follow_a_task_from_its_stop_to_the_import_it_worked_on(tmp_path):
    subject = lab()
    subject.evidence_dir = tmp_path
    subject.run("worker_killed_mid_job")
    sources = kept_case(tmp_path, "worker_killed_mid_job")["sources"]
    stopped = {fact["task"] for fact in sources["ecs"] if fact["kind"] == "stopped-task"}
    assert f"task {1:032x}" in stopped & {fact["worker"] for fact in sources["job"]}


ALARM_NAME = "honua-gate-41234567890-LaunchStack-A1B2C3D4E5F6-ops-Target5xx"


@pytest.mark.parametrize(("text", "shown_text"), [
    (f"state: {ALARM_NAME}", "state: OpsAlarmTarget5xx"),
    (f"state: {ALARM_NAME}Latency", "state: <redacted>"),
    (f"arn:aws:cloudwatch:us-east-1:{ACCOUNT}:alarm:{ALARM_NAME}", "<redacted>"),
    (f"{task_arn(1)} in {ACCOUNT}", f"task {1:032x} in <redacted>"),
    (f"arn:aws:ecs:us-east-1:{ACCOUNT}:service/{'c' * 32}/server", "<redacted>"),
    (f"token {'3f' * 16}", "token <redacted>"),
    ("ip-10-0-0-1.ec2.internal", "<machine>"),
])
def test_only_the_names_of_the_installs_alarms_and_tasks_become_readable(text, shown_text):
    names = ReadableNames({ALARM_NAME: "OpsAlarmTarget5xx"})
    assert redacted(names.in_value({"reason": text})) == {"reason": shown_text}
    assert redacted(names.in_value({"worker": f"{ALARM_NAME}-x"})) == {"worker": "<redacted>"}


def test_the_lane_finds_the_refused_request_by_the_id_the_case_kept(tmp_path):
    subject = lab()
    subject.evidence_dir = tmp_path
    refuse_the_log(subject)
    assert subject.run("expired_credential").overall == "pass"
    kept = tmp_path / "cases" / "expired_credential-attempt-1.json"
    [request] = json.loads(kept.read_text(encoding="utf-8"))["requests"]
    assert re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-02", request["correlationId"])
    subject.aws.overrides.clear()
    lines = case_log(subject.aws, INSTALL_RESOURCES, kept)["lines"]
    assert any(request["correlationId"] in line["line"] for line in lines)


def test_an_id_that_is_not_a_correlation_id_is_not_kept(tmp_path):
    subject = lab()
    subject.evidence_dir = tmp_path
    subject.service._refuse = lambda *_request: Answer(401, headers={"X-Correlation-ID": "k3y" * 15})
    subject.run("expired_credential")
    assert kept_case(tmp_path, "expired_credential")["requests"] == [{"correlationId": "<redacted>"}]


def test_the_history_of_an_alarm_that_did_not_change_is_not_read():
    subject = lab()
    subject.run("upgrade_good_config")
    assert not [call for call in subject.world.calls if call[1] == "describe-alarm-history"]


def test_a_log_that_was_read_only_in_part_says_so():
    world = World()
    for _ in range(LINES_PER_PART + 1):
        world.write_log(**{"@l": "Error"})
    window = (START.isoformat(), (START + dt.timedelta(minutes=5)).isoformat())
    lines = ServerLog(FakeAws(world), LOG_GROUP).read(window, ["?Error"])
    assert len(lines) == LINES_PER_PART + 1
    assert f"only the first {LINES_PER_PART} lines" in lines[-1]["cut"]


def test_the_artifact_keeps_every_source_of_every_case_redacted(tmp_path):
    subject = lab()
    subject.evidence_dir = tmp_path
    subject.world.write_log(**{"@l": "Error", "password": "hunter2-hunter2"})
    subject.world.time.after(100, lambda: subject.world.write_log(**{"@l": "Error", "password": "hunter2-hunter2"}))
    subject.run("bad_image_deploy", "ecs_task_kill")
    kept = {path.name: path.read_text(encoding="utf-8") for path in (tmp_path / "cases").iterdir()}
    assert set(kept) == {"bad_image_deploy-attempt-1.json", "ecs_task_kill-attempt-1.json"}
    for text in kept.values():
        assert set(json.loads(text)["sources"]) == {"inbox", "alarm", "stack-event", "ecs", "log"}
        assert "hunter2" not in text and f":{ACCOUNT}:" not in text
    assert "CannotPullContainerError" in kept["bad_image_deploy-attempt-1.json"]
    assert "@l" in kept["ecs_task_kill-attempt-1.json"]


def test_a_case_that_fails_half_way_still_keeps_its_evidence_before_it_cleans_up(tmp_path):
    subject = lab()
    subject.evidence_dir, subject.world.recovers = tmp_path, False
    red(subject.run("ecs_task_kill"), "timed out waiting for the install to recover")
    [kept] = [json.loads(path.read_text(encoding="utf-8")) for path in (tmp_path / "cases").iterdir()]
    assert "UserInitiated" in json.dumps(kept["sources"]["ecs"])
