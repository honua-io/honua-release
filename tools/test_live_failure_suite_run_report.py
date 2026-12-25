"""What a run says about itself: its own refused calls, the times of its phases, and every ops inbox entry in full."""

from __future__ import annotations

import io
import json
import sys
from types import SimpleNamespace

import pytest

from launch_stack_aws import AwsJsonTransport
from tools.live_failure_fake_service import COMPLETED, Answer
from tools.live_failure_fakes import ACCOUNT, INSTALL_RESOURCES
from tools.live_failure_lab import Lab, lab, red, refuse, refuse_the_log, small_import  # noqa: F401
from tools.live_failure_suite import cli
from tools.live_failure_suite.assertions import observation_from_dict
from tools.live_failure_suite.cause_evidence import LOG_ACCESS
from tools.live_failure_suite.evaluator import render_summary_markdown
from tools.live_failure_suite.models import OutcomeStatus
from tools.live_failure_suite.suite_runner import INBOX_SETTLE_SECONDS, SuiteRun

FINDINGS = "/api/v1/admin/observability/findings"
CACHE_RULE = "cache-inprocess-ttl-exceeds-cdn"
CACHE_FACTS = {
    "id": "cache-finding", "title": "In-process cache TTL exceeds CDN lifetime for Tile",
    "explanation": "The TTL for 'Tile' (3600s) is longer than the CDN lifetime (300s).",
    "subject": {"targetId": "cache", "workloadId": "Tile"}}


def aws_refuses(subject: Lab, operation: tuple[str, str], refused: tuple[str, str]) -> None:
    """The AWS CLI itself fails, with the text it prints for a missing permission."""
    action, resource = refused
    stderr = (f"\nAn error occurred (AccessDeniedException) when calling the {action.split(':')[1]} operation: User: "
              f"arn:aws:sts::{ACCOUNT}:assumed-role/Gate/run is not authorized to perform: {action} on resource: "
              f"{resource} because no identity-based policy allows the {action} action\n")
    subject.aws.overrides[operation] = AwsJsonTransport(
        "us-east-1", runner=lambda *_args, **_options: SimpleNamespace(returncode=254, stdout="", stderr=stderr))


def refuse_the_new_password(subject: Lab) -> None:
    aws_refuses(subject, ("secretsmanager", "put-secret-value"),
                ("secretsmanager:PutSecretValue", INSTALL_RESOURCES["ApplicationDatabaseCredentials"]))


PASSWORD_REFUSED = ("AWS refused the suite's own role secretsmanager:PutSecretValue "
                    "on secret:ApplicationDatabaseCredenti-*")


def test_a_call_refused_after_the_fault_was_marked_and_before_it_was_injected_is_a_rig_fault():
    subject = lab()
    refuse_the_new_password(subject)
    summary = subject.run("expired_credential", "upgrade_good_config")
    rotation, upgrade = summary.results
    assert rotation.status is OutcomeStatus.RIG_FAULT and PASSWORD_REFUSED in rotation.error
    assert upgrade.status is OutcomeStatus.PASS
    assert (summary.exit_code, summary.executed_count) == (1, 1)
    assert (summary.counts["rig_fault"], summary.counts["skipped"], summary.counts["unexpected_fail"]) == (1, 0, 0)
    assert "1 rig faults" in summary.reasons and f"expired_credential: {PASSWORD_REFUSED}" in summary.reasons
    report = render_summary_markdown(summary) + json.dumps(summary.to_dict())
    assert "Rig faults: 1" in report and "| `rig_fault` |" in report
    assert ACCOUNT not in report and "a1B2c3D4e5F6" not in report and "g7H8i9" not in report


def test_a_call_refused_before_anything_was_marked_is_a_rig_fault():
    subject = lab()
    aws_refuses(subject, ("fis", "list-experiment-templates"), ("fis:ListExperimentTemplates", "*"))
    [result] = subject.run("ecs_task_kill").results
    assert result.status is OutcomeStatus.RIG_FAULT and not result.executed
    assert "fis:ListExperimentTemplates on every resource" in result.error


def test_a_read_refused_after_the_injection_is_a_rig_fault_that_hides_no_other_failure():
    subject = lab()
    subject.aws.overrides["cloudformation", "describe-stack-events"] = refuse(
        "cloudformation", "describe-stack-events", "AccessDenied")
    subject.world.time.after(100, lambda: subject.world.find("job-failed"))
    summary = subject.run("ecs_task_kill")
    [result] = summary.results
    assert result.status is OutcomeStatus.RIG_FAULT and result.executed
    red(summary, "AWS refused the suite's own role cloudformation describe-stack-events")
    red(summary, "unexpected ops-inbox entries: job-failed")


def test_a_refused_clean_up_is_a_rig_fault():
    subject = lab()
    subject.aws.overrides["cloudformation", "execute-change-set"] = lambda *_: 1 / 0
    subject.aws.overrides["cloudformation", "delete-change-set"] = refuse(
        "cloudformation", "delete-change-set", "AccessDenied")
    [result] = subject.run("upgrade_good_config").results
    assert result.status is OutcomeStatus.RIG_FAULT and "ZeroDivisionError" in result.error


def test_a_refusal_of_the_installers_own_script_is_a_rig_fault():
    subject = lab()
    subject.script = lambda *_args, **_options: SimpleNamespace(returncode=254, stdout="", stderr=(
        "An error occurred (AccessDenied) when calling the CreateChangeSet operation: User: x is not authorized to "
        f"perform: cloudformation:CreateChangeSet on resource: arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/"
        "honua-gate-41234567890/11111111-aaaa"))
    [result] = subject.run("upgrade_good_config").results
    assert result.status is OutcomeStatus.RIG_FAULT
    assert "cloudformation:CreateChangeSet on stack:honua-gate-*" in result.error


@pytest.mark.parametrize(("closed", "status"), [(set(), OutcomeStatus.PASS), ({LOG_ACCESS}, OutcomeStatus.RIG_FAULT)])
def test_only_a_log_refusal_nobody_expects_is_a_rig_fault(closed, status):
    subject = lab()
    subject.closed_issues = closed
    refuse_the_log(subject)
    [result] = subject.run("expired_credential").results
    assert result.status is status


def test_a_refusal_outside_every_case_fails_the_run_and_names_the_call():
    subject = lab()
    subject.aws.overrides["elbv2", "describe-target-health"] = refuse("elbv2", "describe-target-health", "AccessDenied")
    summary = subject.run("ecs_task_kill")
    assert "AWS refused the suite's own role elbv2 describe-target-health" in "; ".join(summary.reasons)


def test_an_error_that_is_no_refusal_is_no_rig_fault():
    subject = lab()
    subject.aws.overrides["fis", "start-experiment"] = refuse("fis", "start-experiment", "ValidationException")
    assert subject.run("ecs_task_kill").results[0].status is OutcomeStatus.SKIPPED


def test_a_recorded_rig_fault_is_still_one_when_read_back():
    assert observation_from_dict({"caseId": "x", "executed": False, "rigFaults": ["refused"]}).rig_faults == ("refused",)


def phases_of(result) -> list[str]:
    return [item["phase"] for item in result.phases]


COMMON_PHASES = ["waiting for health", "preparing", "injecting", "confirming the fault", "recovering",
                 "gathering evidence", "watching the inbox", "checking the outcome", "collecting the cause evidence",
                 "cleaning up"]


def test_every_phase_of_a_case_has_its_start_and_duration():
    subject = lab()
    summary = subject.run("ecs_task_kill")
    [result] = summary.results
    assert phases_of(result) == COMMON_PHASES
    took = {item["phase"]: item["seconds"] for item in result.phases}
    assert took["recovering"] > 30 and 180 <= took["watching the inbox"] < 200
    starts = [item["startedAt"] for item in result.phases]
    assert starts == sorted(starts) and result.to_dict()["phases"] == list(result.phases)
    assert f"| `ecs_task_kill` | 1 | recovering | {starts[4]} | {took['recovering']} |" in render_summary_markdown(summary)


def test_the_evidence_of_an_interrupted_import_is_timed_in_its_parts():
    subject = lab()
    subject.service.interrupted_outcome = COMPLETED
    [result] = subject.run("worker_killed_mid_job").results
    took = {item["phase"]: item["seconds"] for item in result.phases}
    assert took["gathering evidence: remaining imports"] > 60
    assert took["gathering evidence: publishing"] >= 200 > took["gathering evidence: counting rows"] > 0


def test_every_attempt_of_a_case_has_its_own_phases():
    subject = lab()
    subject.service.rows_per_second *= 400 / 140
    subject.service.interrupted_outcome = COMPLETED
    [result] = subject.run("worker_killed_mid_job").results
    assert [item["attempt"] for item in result.phases if item["phase"] == "injecting"] == [1, 2]


def test_a_case_that_fails_half_way_keeps_the_phases_it_reached():
    subject = lab()
    subject.world.recovers = False
    first, second = subject.run("ecs_task_kill", "upgrade_good_config").results
    assert phases_of(first) == [*COMMON_PHASES[:5], *COMMON_PHASES[-2:]]
    assert phases_of(second) == ["waiting for health"] and second.phases[0]["seconds"] >= 1200
    assert "the case never started" in second.error


def test_progress_reaches_the_job_log_while_the_run_goes_on(monkeypatch):
    subject, written = lab(), io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(written))
    stop_task, seen = subject.world.stop_task, []

    def look_then_stop():
        seen.append(written.getvalue().decode())
        return stop_task()

    subject.world.stop_task = look_then_stop
    subject.run("ecs_task_kill")
    assert "ecs_task_kill: starting" in seen[0] and "ecs_task_kill: confirming the fault" in seen[0]


def open_at_rest(subject: Lab, **facts) -> None:
    """A standing condition: the server dates its entry anew at each read, as it does until it opened an episode."""
    send = subject.service.send

    def with_standing_entry(method, url, **options):
        subject.world.findings = [item for item in subject.world.findings if item["id"] != CACHE_FACTS["id"]]
        subject.world.find(CACHE_RULE, **{**CACHE_FACTS, **facts})
        return send(method, url, **options)

    subject.service.send = with_standing_entry


def test_an_entry_open_at_rest_fails_the_run_in_full_and_no_case():
    subject = lab()
    open_at_rest(subject)
    summary = subject.run("ecs_task_kill", "upgrade_good_config")
    red(summary, f"open at rest, before any case: {CACHE_RULE}; {CACHE_RULE} (warning): {CACHE_FACTS['title']}")
    assert [item.status for item in summary.results] == [OutcomeStatus.PASS] * 2
    assert len(summary.reasons) == 1
    [entry] = subject.last_run.inbox_at_rest["open"]
    assert entry["subject"] == CACHE_FACTS["subject"] and entry["detectedAt"] and entry["severity"] == "warning"
    assert entry["explanation"] == CACHE_FACTS["explanation"]


def test_an_entry_from_long_before_the_run_counts_at_rest():
    subject = lab()
    subject.world.find("ecs-task-oom", detectedAt="2026-12-01T00:00:00+00:00")
    red(subject.run("ecs_task_kill"), "open at rest, before any case: ecs-task-oom")


def test_the_inbox_is_judged_before_the_suites_own_layer_exists():
    subject = lab()
    submit = subject.service._import

    def import_and_report(options):
        subject.world.find("gp-queue-depth")
        return submit(options)

    subject.service._import = import_and_report
    summary = subject.run("ecs_task_kill")
    assert subject.last_run.inbox_at_rest == {"open": [], "closedWhileSettling": []}
    red(summary, "outside every case: gp-queue-depth")


def test_an_entry_that_closes_while_the_install_settles_is_kept_and_not_red():
    subject = lab()
    subject.world.find("cloudwatch-alarm")
    subject.world.time.after(INBOX_SETTLE_SECONDS / 2, subject.world.clear_alarms)
    assert subject.run("ecs_task_kill").overall == "pass"
    [entry] = subject.last_run.inbox_at_rest["closedWhileSettling"]
    assert entry["rule"] == "cloudwatch-alarm"


def test_an_entry_that_closed_and_comes_back_in_a_case_is_the_cases():
    subject = lab()
    subject.world.find("disk-full", id="disk")
    subject.world.time.after(INBOX_SETTLE_SECONDS + 8, lambda: subject.world.findings.clear())
    subject.world.time.after(INBOX_SETTLE_SECONDS + 100, lambda: subject.world.find("disk-full", id="disk"))
    summary = subject.run("ecs_task_kill")
    assert "unexpected ops-inbox entries: disk-full" in summary.results[0].error


@pytest.mark.parametrize("answer", [Answer(403), Answer(200, {"data": {}}), Answer(200, {"data": {"findings": ["x"]}})])
def test_an_inbox_that_cannot_be_read_at_rest_is_red_and_the_cases_still_run(answer):
    subject = lab()
    send = subject.service.send

    def unreadable(method, url, **options):
        found = send(method, url, **options)
        return answer if url.endswith(FINDINGS) and not subject.service.tables else found

    subject.service.send = unreadable
    summary = subject.run("ecs_task_kill")
    red(summary, "the ops inbox could not be read at rest")
    assert "notRead" in subject.last_run.inbox_at_rest and summary.executed_count == 1


FULL_ENTRY = {"title": "A queue is deep", "explanation": f"Account {ACCOUNT} waits", "subject": {"targetId": "queue"}}


def test_an_unexpected_entry_of_a_case_is_recorded_in_full():
    subject = lab()
    subject.world.time.after(100, lambda: subject.world.find("gp-queue-depth", **FULL_ENTRY))
    summary = subject.run("ecs_task_kill")
    red(summary, "gp-queue-depth (warning): A queue is deep: Account <redacted> waits [subject {\"targetId\": \"queue\"}, "
                 "detected 2026-12-22T")
    [entry] = summary.results[0].to_dict()["opsInboxEntries"]
    assert {"rule", "severity", "title", "explanation", "subject", "detectedAt"} <= entry.keys()
    assert ACCOUNT not in json.dumps(entry)


def test_an_entry_outside_every_case_is_recorded_in_full():
    subject = lab()
    submit = subject.service._import

    def import_and_report(options):
        subject.world.find("gp-queue-depth", **FULL_ENTRY)
        return submit(options)

    subject.service._import = import_and_report
    red(subject.run("ecs_task_kill"), "Account <redacted> waits [subject")
    [entry] = subject.last_run.inbox_outside_cases
    assert entry["subject"] == {"targetId": "queue"} and entry["detectedAt"]


def test_the_report_file_holds_the_inbox_at_rest_and_outside_cases(tmp_path, monkeypatch):
    at_rest, outside = {"open": [{"rule": "a"}]}, [{"rule": "b"}]
    monkeypatch.setattr(cli, "_run_or_report", lambda *_: SuiteRun(inbox_at_rest=at_rest, inbox_outside_cases=outside))
    monkeypatch.setattr(cli, "load_issue_states", lambda *_: None)
    monkeypatch.setattr(cli, "http_sender", lambda: None)
    journal = tmp_path / "stacks.json"
    journal.write_text(json.dumps({"install": {"templateUrl": "https://x"}}))
    cli.main(["run", "--stack-name", "honua-gate-1", "--case-set", "custom", "--cases", "ecs_task_kill", "--run-token",
              "t", "--harness", str(tmp_path), "--install-journal", str(journal), "--out", str(tmp_path), "--execute"])
    assert json.loads((tmp_path / "summary.json").read_text())["opsInbox"] == {"atRest": at_rest, "outsideCases": outside}
