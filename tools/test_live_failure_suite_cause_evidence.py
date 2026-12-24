"""Every case must show what caused its fault, or name the open issue that what it cannot show yet waits for."""

from __future__ import annotations

import json

import pytest

from launch_stack_aws import AwsCommandError
from tools.live_failure_fake_service import COMPLETED, Answer
from tools.live_failure_fakes import ACCOUNT, ALARMS, BAD_IMAGE, DATABASE, MISSING_SECRET_REASON
from tools.live_failure_lab import HA, Lab, lab, red, shown, small_import  # noqa: F401
from tools.live_failure_suite import evaluate_suite, get_case, render_summary_markdown
import live_failure_suite.cli as cli
from tools.live_failure_suite.cause_catalogue import (
    CAUSE_EVIDENCE, FINDING_REASONS, INSTALLER_EVENTS, JOB_AND_UPDATE_REASONS, LIVENESS, OPERATIONS_NOTICES)
from tools.live_failure_suite.issue_states import load_issue_states, read_issue_states
from tools.live_failure_suite.models import CaseObservation, OutcomeStatus

DATABASE_LINE = "a request or readiness failure that names the database"
REFUSED_KEY = "the refused key's request"


def evidence_of(subject: Lab, case_id: str) -> dict[str, dict]:
    """The case's evidence by what it shows, from the summary that a reader gets."""
    summary = subject.run(case_id)
    [result] = json.loads(json.dumps(summary.to_dict()))["cases"]
    [judged] = [item["measured"] for item in result["assertions"] if item["name"] == "cause_evidence"]
    assert all(item["shows"] in render_summary_markdown(summary) for item in judged)
    return {item["shows"]: item for item in judged}


def variant_of(case_id: str) -> Lab:
    return lab(HA) if case_id == "database_failover" else lab()


def report_as(lab_: Lab, rule: str, **facts) -> None:
    """The service reports this rule with these facts instead of its usual ones."""
    find = lab_.world.find
    lab_.world.find = lambda found, **usual: find(found, **({**usual, **facts} if found == rule else usual))


@pytest.mark.parametrize("case_id", sorted(CAUSE_EVIDENCE))
def test_every_case_shows_its_cause_or_names_the_open_issue_it_waits_for(case_id):
    subject = variant_of(case_id)
    evidence = evidence_of(subject, case_id)
    assert set(evidence) == {item.shows for item in CAUSE_EVIDENCE[case_id]}
    for item in evidence.values():
        assert item["status"] in ("found", "not-applicable", "expected-missing")
        assert item["openIssues"] or item["status"] != "expected-missing"
        assert item["held"] or item["status"] == "not-applicable"


@pytest.mark.parametrize(("case_id", "issues"), [
    ("database_failover", {FINDING_REASONS}),
    ("bad_config_push", {FINDING_REASONS, OPERATIONS_NOTICES}),
    ("bad_image_deploy", {FINDING_REASONS}),
    ("bake_time_synthetic_probe", {OPERATIONS_NOTICES}),
    ("bake_time_synthetic_probe", {JOB_AND_UPDATE_REASONS, INSTALLER_EVENTS}),
])
def test_missing_evidence_fails_the_case_once_every_issue_that_provides_it_is_closed(case_id, issues):
    subject = variant_of(case_id)
    subject.closed_issues = issues
    red(subject.run(case_id), "not shown:")
    for still_open in issues:
        subject = variant_of(case_id)
        subject.closed_issues = issues - {still_open}
        assert subject.run(case_id).overall == "pass"


def test_an_expected_failure_still_has_to_show_its_cause():
    subject = lab()
    subject.world.fail_to_start = lambda *_facts: None
    summary = subject.run("bad_config_push")
    assert summary.results[0].status is OutcomeStatus.UNEXPECTED_FAIL
    red(summary, "not shown: the missing secret")


def test_a_miss_prints_what_the_source_did_contain():
    subject = lab()
    subject.world.fail_to_start = lambda *_facts: subject.world.retire(
        "task/other", ("EssentialContainerExited", "Essential container in task exited"), {"exitCode": 0})
    red(subject.run("bad_config_push"), "Essential container in task exited")


def test_a_pull_error_of_another_image_proves_nothing_about_the_bad_one():
    subject = lab()
    fail = subject.world.fail_to_start
    subject.world.fail_to_start = lambda reason, container: fail(
        reason, {**container, "image": BAD_IMAGE.replace("b" * 64, "c" * 64)})
    red(subject.run("bad_image_deploy"), "not shown: the pull or start error")


@pytest.mark.parametrize("reason", ["", "Resource update cancelled"])
@pytest.mark.parametrize("case_id", ["bad_config_push", "upgrade_bad_image"])
def test_a_failed_service_without_its_own_reason_is_red(case_id, reason):
    subject = lab()
    record = subject.world.record_event
    subject.world.record_event = lambda resource, status, why="": record(
        resource, status, reason if status == "UPDATE_FAILED" else why)
    red(subject.run(case_id), "not shown: the failed service resource")


def test_the_missing_secret_in_the_notice_satisfies_the_closed_issue():
    subject = lab()
    subject.closed_issues = {FINDING_REASONS, OPERATIONS_NOTICES}
    report_as(subject, "ecs-deployment-failed", explanation=MISSING_SECRET_REASON)
    assert subject.run("bad_config_push").overall == "pass"


def test_a_stopped_task_with_another_stop_code_is_red():
    subject = lab()
    retire = subject.world.retire
    subject.world.retire = lambda arn, _stop, container: retire(arn, ("TaskFailedToStart", "unknown"), container)
    red(subject.run("ecs_task_kill"), "not shown: the stopped task with its stop code")


def test_a_notice_that_blames_the_database_for_a_killed_task_is_red():
    subject = lab()
    subject.world.time.after(60, lambda: subject.world.raise_alarm("OpsAlarmTarget5xx"))
    report_as(subject, "cloudwatch-alarm", title="The database is overloaded")
    red(subject.run("ecs_task_kill"), "not shown: no entry that blames")


@pytest.mark.parametrize("subject_field", [{}, {"targetId": f"arn:aws:rds:us-east-1:{ACCOUNT}:db:{DATABASE}-other"}])
def test_a_failover_entry_must_be_about_the_database_of_the_install(subject_field):
    subject = lab(HA)
    report_as(subject, "rds-failover", subject=subject_field)
    red(subject.run("database_failover"), "not shown: a failover entry about this database")


def test_a_failover_that_no_log_line_names_is_red():
    subject = lab(HA)
    write = subject.world.write_log
    subject.world.write_log = lambda **_line: write(**{"@l": "Warning", "@mt": "A slow request"})
    red(subject.run("database_failover"), f"not shown: {DATABASE_LINE}")


def test_a_log_line_that_arrives_late_is_waited_for():
    subject = lab(HA)
    read, reads = subject.aws.logs_filter_log_events, []

    def empty_at_first(*command):
        reads.append(command)
        options = dict(zip(command[2::2], command[3::2]))
        return read(options, []) if len(reads) > 1 else {"events": []}

    subject.aws.overrides["logs", "filter-log-events"] = empty_at_first
    assert evidence_of(subject, "database_failover")[DATABASE_LINE]["status"] == "found"


@pytest.mark.parametrize(("statuses", "status"), [([200], "found"), ([200, 503], "expected-missing")])
def test_liveness_must_answer_every_time_it_is_sampled(statuses, status):
    subject = lab(HA)
    answers = iter(statuses)
    subject.service.liveness = lambda: Answer(next(answers, 200))
    evidence = evidence_of(subject, "database_failover")
    assert evidence["liveness answers 200 all through"]["status"] == status


def test_a_failover_whose_liveness_drops_is_red_once_its_issue_is_closed():
    subject = lab(HA)
    subject.closed_issues = {LIVENESS}
    subject.service.liveness = lambda: Answer(503)
    red(subject.run("database_failover"), "not shown: liveness answers 200")


@pytest.mark.parametrize("stage", ["diagnosed:deployment_unknown", "diagnosed:tasks_unhealthy"])
@pytest.mark.parametrize(("closed", "overall"), [
    (set(), "pass"), ({LIVENESS}, "pass"), ({INSTALLER_EVENTS}, "pass"), ({LIVENESS, INSTALLER_EVENTS}, "fail")])
def test_a_notice_that_blames_the_tasks_is_tolerated_until_both_issues_are_closed(stage, closed, overall):
    subject = lab(HA)
    subject.closed_issues = closed
    fail_over = subject.world.fail_over

    def fail_over_and_blame():
        subject.world.report_watchdog_stage(stage)
        return fail_over()

    subject.world.fail_over = fail_over_and_blame
    assert subject.run("database_failover").overall == overall


def test_a_resumed_import_shows_the_attempt_it_lost_with_its_worker():
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    resumed = "the lost attempt of an import another worker took over, with the first worker"
    assert evidence_of(subject, "worker_killed_mid_job")[resumed]["status"] == "found"

    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    subject.service._lose_attempt = lambda _job: None
    assert evidence_of(subject, "worker_killed_mid_job")[resumed]["status"] == "expected-missing"


def test_a_failed_import_must_be_named_by_the_entry_that_reports_it():
    subject = lab()
    report_as(subject, "background-job-failed", evidenceRefs=["execution-job:job-99"])
    red(subject.run("worker_killed_mid_job"), "not shown: a failed-job entry that names the job")


def test_the_refused_key_is_found_by_the_id_of_its_own_request():
    subject = lab()
    assert evidence_of(subject, "expired_credential")[REFUSED_KEY]["status"] == "found"
    subject = lab()
    refuse = subject.service._refuse

    def answer_with_another_id(*request):
        answer = refuse(*request)
        answer.headers["X-Correlation-ID"] = f"00-{99:032x}-{99:016x}-01"
        return answer

    write = subject.world.write_log
    subject.world.write_log = lambda **line: write(**{"@l": "Warning", **line})
    subject.service._refuse = answer_with_another_id
    red(subject.run("expired_credential"), f"not shown: {REFUSED_KEY}")


def test_the_undo_must_name_the_alarm_that_fired():
    subject = lab()
    update = subject.world.update_stacks
    subject.world.update_stacks = lambda status, reason="": update(
        status, reason.replace(ALARMS["OpsAlarmTarget5xx"], ALARMS["OpsAlarmEdge5xx"]))
    red(subject.run("bake_time_synthetic_probe"), "not shown: the undo's reason")


def test_an_alarm_during_a_good_upgrade_is_red_even_when_no_entry_reports_it():
    subject = lab()
    subject.world.find = lambda _rule, **_facts: None
    subject.world.time.after(60, lambda: subject.world.raise_alarm("OpsAlarmTargetLatency"))
    subject.world.time.after(65, subject.world.clear_alarms)
    red(subject.run("upgrade_good_config"), "not shown: no alarm")


def refuse(service: str, operation: str, code: str):
    def refused(*_command):
        raise AwsCommandError(f"aws {service} {operation} failed ({code})", code)
    return refused


def test_a_log_the_role_may_not_read_is_recorded_and_fails_nothing():
    subject = lab(HA)
    subject.aws.overrides["logs", "filter-log-events"] = refuse("logs", "filter-log-events", "AccessDeniedException")
    summary = subject.run("database_failover")
    assert summary.overall == "pass"
    assert f"{DATABASE_LINE} | log | `unavailable` |" in render_summary_markdown(summary)


@pytest.mark.parametrize(("case_id", "command", "code"), [
    ("database_failover", ("logs", "filter-log-events"), "ThrottlingException"),
    ("bad_config_push", ("ecs", "list-tasks"), "AccessDeniedException"),
])
def test_only_a_refused_log_is_excused(case_id, command, code):
    subject = variant_of(case_id)
    subject.aws.overrides[command] = refuse(*command, code)
    red(subject.run(case_id), code)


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


def write_refusals(subject: Lab, action: str, times: int) -> None:
    for second in range(times):
        subject.world.time.after(30 + second, lambda: subject.world.write_log(**{
            "@l": "Error", "@x": f"User: x is not authorized to perform: {action} on resource: y"}))


@pytest.mark.parametrize(("action", "times", "overall"), [
    ("s3:PutObject", 3, "fail"), ("s3:PutObject", 1, "pass"), ("s3:GetObject", 3, "pass"), ("s3:PutObject", 0, "pass")])
def test_a_write_that_aws_keeps_refusing_the_server_fails_the_run(action, times, overall):
    subject = lab()
    write_refusals(subject, action, times)
    summary = subject.run("ecs_task_kill")
    assert summary.overall == overall
    assert ("AWS refused the server s3:PutObject 3 times" in summary.reasons) == (overall == "fail")


def test_an_observation_without_judged_evidence_or_with_an_unknown_status_never_passes():
    spec = get_case("upgrade_good_image")
    evidence = shown("upgrade_good_image")
    for judged, said in ((None, "cause_evidence"), (evidence[:1], "cause_evidence"),
                         ([{**evidence[0], "status": "expected-missing"}, evidence[1]], "not shown:")):
        observation = CaseObservation(spec.case_id, True, recovery_seconds=1.0, cause_evidence=judged)
        [result] = evaluate_suite((spec,), {spec.case_id: observation}).results
        [found] = [item for item in result.assertions if item.name == "cause_evidence"]
        assert not found.passed and said in f"{found.detail} {result.missing_assertions}"


def test_the_failed_service_of_the_nested_stack_is_shown_with_its_reason():
    held = evidence_of(lab(), "upgrade_bad_config")["the failed service resource with its reason"]["held"]
    assert "Circuit Breaker" in held


def answer_states(monkeypatch, answers: dict[str, tuple[int, str]]) -> list[tuple[str, str]]:
    """Issues answer as GitHub does; returns each request's path and token."""
    asked = []
    for name, value in (("HONUA_SERVER_REPOSITORY", "o/server"), ("HONUA_GATE_HARNESS_REPOSITORY", "o/hidden-name"),
                        ("SERVER_ISSUES_TOKEN", "server-token"), ("INSTALLER_ISSUES_TOKEN", "installer-token")):
        monkeypatch.setenv(name, value)

    def send(_method, url, headers, **_options):
        path = url.split("/repos/")[1]
        asked.append((path, headers["Authorization"]))
        status, state = answers.get(path.split("/")[1], (200, "open"))
        if status == 0:
            raise ConnectionError(f"no route to {url}")
        return Answer(status, {"state": state})

    monkeypatch.setattr("live_failure_suite.cli.http_sender", lambda: send)
    return asked


def read_states(out) -> int:
    return cli.main(["read-issue-states", "--case-set", "custom", "--cases", "bake_time_synthetic_probe",
                     "--out", str(out)])


def test_the_states_are_read_once_with_each_repositorys_own_token_and_kept_for_the_run(tmp_path, monkeypatch):
    asked = answer_states(monkeypatch, {"hidden-name": (200, "closed")})
    assert read_states(tmp_path) == 0
    assert asked == [("o/hidden-name/issues/439", "Bearer installer-token"),
                     ("o/server/issues/12101", "Bearer server-token"), ("o/server/issues/12199", "Bearer server-token")]
    issues = load_issue_states(tmp_path, [INSTALLER_EVENTS, OPERATIONS_NOTICES])
    assert not issues.is_open(INSTALLER_EVENTS) and issues.is_open(OPERATIONS_NOTICES)
    with pytest.raises(ValueError, match="was not read"):
        load_issue_states(tmp_path, [LIVENESS])


@pytest.mark.parametrize("answer", [(500, "open"), (200, "draft"), (0, "")])
def test_an_unreadable_state_stops_the_run_without_naming_the_repository(tmp_path, monkeypatch, answer):
    answer_states(monkeypatch, {"hidden-name": answer})
    with pytest.raises(ValueError, match="issue 439 of the installer") as stopped:
        read_issue_states([INSTALLER_EVENTS], cli.http_sender())
    assert "hidden-name" not in str(stopped.value)
    assert read_states(tmp_path) == 1
    assert not (tmp_path / "issue-states.json").exists()


@pytest.mark.parametrize("status", [401, 403, 404])
def test_an_issue_the_token_may_not_read_counts_as_open_with_a_warning(tmp_path, monkeypatch, capsys, status):
    answer_states(monkeypatch, {"hidden-name": (status, "closed")})
    assert read_states(tmp_path) == 0
    assert load_issue_states(tmp_path, [INSTALLER_EVENTS]).is_open(INSTALLER_EVENTS)
    assert json.loads((tmp_path / "issue-states.json").read_text())[INSTALLER_EVENTS] == "no access"
    printed = capsys.readouterr().out
    assert "::warning::The token may not read issue 439 of the installer" in printed and "hidden-name" not in printed
