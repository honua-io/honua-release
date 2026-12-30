"""What a run says about itself: its own refused calls, the times of its phases, its progress and its summary."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
from types import SimpleNamespace

import pytest

from launch_stack_aws import AwsJsonTransport
from tools.live_failure_fake_service import COMPLETED, USUAL_IMPORT_ROWS
from tools.live_failure_fakes import ACCOUNT, INSTALL_RESOURCES
from tools.live_failure_lab import HA, Lab, lab, red, refuse, refuse_the_log, small_import  # noqa: F401
from tools.live_failure_suite import cli
from tools.live_failure_suite.assertions import observation_from_dict
from tools.live_failure_suite.cases import get_case
from tools.live_failure_suite.cause_evidence import LOG_ACCESS
from tools.live_failure_suite.evaluator import evaluate_case, render_summary_markdown
from tools.live_failure_suite.models import CaseObservation, OutcomeStatus
from tools.live_failure_suite.suite_runner import SuiteRun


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


def test_each_case_says_when_it_was_observed_in_the_form_a_release_gate_reads():
    subject = lab()
    started = subject.world.time.clock().moment().utc
    killed, upgraded = subject.run("ecs_task_kill", "upgrade_good_config").to_dict()["cases"]
    for case in (killed, upgraded):
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", case["observedAt"])
    assert started[:19] < killed["observedAt"][:19] < upgraded["observedAt"][:19] <= subject.world.time.clock().moment().utc[:19]


def test_a_case_that_never_ran_has_no_time():
    never_ran = CaseObservation("ecs_task_kill", executed=False)
    assert evaluate_case(get_case("ecs_task_kill"), never_ran).to_dict()["observedAt"] is None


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


def test_a_rig_fault_hides_neither_the_failed_clean_up_nor_the_failed_assertions():
    subject = lab()
    subject.aws.overrides["cloudformation", "describe-stack-events"] = refuse(
        "cloudformation", "describe-stack-events", "AccessDenied")
    subject.service.interrupted_outcome = COMPLETED
    subject.service.lost_rows = USUAL_IMPORT_ROWS - 5
    subject.service.lacks_table_delete = True
    summary = subject.run("worker_killed_mid_job")
    [result] = summary.results
    assert result.status is OutcomeStatus.RIG_FAULT
    for part in ("AWS refused the suite's own role", "has no route to delete", f"with 5 of {USUAL_IMPORT_ROWS} rows"):
        assert part in result.error
    [also] = [reason for reason in summary.reasons if "beside its rig fault it failed" in reason]
    assert "no_partial_layer" in also


def test_a_call_refused_while_a_case_waits_for_health_is_a_rig_fault_of_that_case():
    subject = lab()
    submit = subject.service._import

    def import_then_lose_the_permission(options):
        subject.aws.overrides["elbv2", "describe-target-health"] = refuse(
            "elbv2", "describe-target-health", "AccessDenied")
        return submit(options)

    subject.service._import = import_then_lose_the_permission
    [result] = subject.run("ecs_task_kill").results
    assert result.status is OutcomeStatus.RIG_FAULT and not result.executed
    assert "describe-target-health" in result.error and phases_of(result) == ["waiting for health"]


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
    attempts = [[item["phase"] for item in result.phases if item["attempt"] == number] for number in (1, 2)]
    for phases in attempts:
        assert (phases[0], phases[-1]) == ("waiting for health", "cleaning up")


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


def progress_of(subject: Lab, *case_ids: str) -> list[str]:
    with contextlib.redirect_stdout(io.StringIO()) as written:
        subject.run(*case_ids)
    return written.getvalue().splitlines()


def test_progress_names_the_status_of_a_case_and_the_settling_of_the_inbox():
    lines = progress_of(lab(), "ecs_task_kill")
    assert "ops inbox: settling" in lines
    assert any(re.fullmatch(r"ops inbox: settled after \d+ s, 0 open, 0 closed", line) for line in lines)
    assert any(line.startswith("ecs_task_kill: pass: recovered in ") for line in lines)
    subject = lab()
    refuse_the_new_password(subject)
    assert any(line.startswith("expired_credential: rig_fault: AWS refused")
               for line in progress_of(subject, "expired_credential"))


def test_a_text_of_the_inbox_cannot_give_the_job_a_command():
    subject = lab()
    explanation = "first line\n::error::second\r\n::add-mask::x"
    subject.world.time.after(130, lambda: subject.world.find("job-failed", explanation=explanation))
    lines = progress_of(subject, "ecs_task_kill")
    assert any("first line ::error::second" in line for line in lines)
    assert not [line for line in lines if line.startswith("::")]
    [entry] = subject.last_run.observations["ecs_task_kill"].ops_inbox_records
    assert entry["explanation"] == "first line ::error::second ::add-mask::x"


def test_an_error_of_several_lines_cannot_give_the_job_a_command():
    def fail(*_command):
        raise RuntimeError("first line\n::error::second")

    subject = lab()
    subject.aws.overrides["fis", "start-experiment"] = fail
    lines = progress_of(subject, "ecs_task_kill")
    assert any("first line ::error::second" in line for line in lines)
    assert not [line for line in lines if line.startswith("::")]


def test_a_detail_too_long_for_its_cell_is_in_the_summary_in_full():
    subject = lab(HA)
    subject.service.lacks_table_delete = True
    subject.aws.overrides["cloudformation", "describe-stack-events"] = refuse(
        "cloudformation", "describe-stack-events", "AccessDenied")
    subject.world.time.after(300, lambda: subject.world.find("job-failed", explanation="long " * 200))
    summary = subject.run("worker_killed_mid_job")
    left = [name for name in subject.service.tables if name.startswith("imported_gate_job_")]
    text = render_summary_markdown(summary)
    assert left and all(f"public.{name} was left behind" in text for name in left)
    assert len(summary.results[0].error) > 600 and "`worker_killed_mid_job` in full: " in text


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
