"""Every ops inbox entry the run has seen is recorded in full and judged once: at rest, by a case, or by the run."""

from __future__ import annotations

import json

import pytest

from tools.live_failure_fake_service import Answer
from tools.live_failure_fakes import ACCOUNT, ALARMS
from tools.live_failure_lab import HA, Lab, lab, red, small_import  # noqa: F401
from tools.live_failure_suite.case_session import CaseSession
from tools.live_failure_suite.models import OutcomeStatus
from tools.live_failure_suite.suite_runner import INBOX_SETTLE_SECONDS

FINDINGS = "/api/v1/admin/observability/findings"
CACHE_RULE = "cache-inprocess-ttl-exceeds-cdn"
CACHE_FACTS = {
    "id": "cache-finding", "title": "In-process cache TTL exceeds CDN lifetime for Tile",
    "explanation": "The TTL for 'Tile' (3600s) is longer than the CDN lifetime (300s).",
    "subject": {"targetId": "cache", "workloadId": "Tile"}}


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


@pytest.mark.parametrize("answer", [Answer(403), Answer(200, {"data": {}}), Answer(200, {"data": {"findings": ["x"]}}),
                                    Answer(200, {"data": {"findings": []}})])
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


def test_an_entry_dated_before_the_run_that_appears_during_it_is_red():
    subject = lab()
    subject.world.time.after(60, lambda: subject.world.find("ecs-task-oom", detectedAt="2026-12-01T00:00:00+00:00"))
    red(subject.run("ecs_task_kill"), "outside every case: ecs-task-oom")
    assert [entry["rule"] for entry in subject.last_run.inbox_outside_cases] == ["ecs-task-oom"]


@pytest.mark.parametrize("first_shown_after", [0, 60])
def test_an_entry_that_only_one_of_two_tasks_shows_is_red_and_blamed_on_no_case(first_shown_after):
    subject, reads = lab(HA), []
    entry = {"id": "x", "rule": "ecs-task-oom", "severity": "warning", "title": "Out of memory", "explanation": "",
             "subject": {}, "evidenceRefs": [], "detectedAt": "2026-12-01T00:00:00+00:00"}
    answer = subject.service._inbox

    def from_one_of_two_tasks():
        reads.append(subject.world.time.now)
        shown = [entry] if len(reads) % 2 == 0 and reads[-1] - reads[0] >= first_shown_after else []
        return {**answer(), "findings": shown}

    subject.service._inbox = from_one_of_two_tasks
    summary = subject.run("ecs_task_kill")
    where = "outside every case" if first_shown_after else "open at rest, before any case"
    red(summary, f"{where}: ecs-task-oom")
    assert len([reason for reason in summary.reasons if "ecs-task-oom" in reason]) == 1
    assert summary.results[0].status is OutcomeStatus.PASS


def test_a_feed_that_fails_while_the_inbox_settles_keeps_what_was_seen():
    subject = lab()
    subject.world.find("disk-full")
    send, reads = subject.service.send, []

    def fails_after_three_reads(method, url, **options):
        if url.endswith(FINDINGS):
            reads.append(url)
            if len(reads) > 3 and not subject.service.tables:
                return Answer(403)
        return send(method, url, **options)

    subject.service.send = fails_after_three_reads
    summary = subject.run("ecs_task_kill")
    red(summary, "the ops inbox could not be read at rest")
    red(summary, "open at rest, before any case: disk-full")
    assert "answered 403" in subject.last_run.inbox_at_rest["notRead"]
    assert [entry["rule"] for entry in subject.last_run.inbox_at_rest["open"]] == ["disk-full"]


def test_an_entry_that_closed_while_the_install_became_healthy_is_listed():
    subject = lab()
    subject.world.raise_alarm(next(iter(ALARMS)))
    subject.world.time.after(120, subject.world.clear_alarms)
    subject.run("ecs_task_kill")
    [entry] = subject.last_run.inbox_at_rest["closedWhileSettling"]
    assert entry["rule"] == "cloudwatch-alarm"


@pytest.mark.parametrize("completeness", ["unavailable", "partial"])
def test_an_inbox_that_could_not_read_a_source_is_not_empty(completeness):
    subject = lab()
    subject.service.source_completeness["external_events"] = completeness
    summary = subject.run("ecs_task_kill")
    named = f"honua_ops_findings.external_events ({completeness})"
    red(summary, "the ops inbox could not be read at rest")
    assert named in subject.last_run.inbox_at_rest["notRead"] and named in summary.results[0].error


def test_a_source_that_comes_back_in_time_is_no_failure():
    subject = lab()
    sources = subject.service.source_completeness
    sources["external_events"] = "unavailable"
    subject.world.time.after(100, sources.clear)
    subject.world.time.after(250, lambda: sources.update(external_events="unavailable"))
    subject.world.time.after(330, sources.clear)
    assert subject.run("ecs_task_kill").overall == "pass"


def test_a_source_that_cannot_be_read_for_a_moment_does_not_fail_the_last_look_of_a_case(monkeypatch):
    subject, look = lab(), CaseSession.require_lasting_recovery

    def look_while_a_source_is_gone(session):
        look(session)
        subject.service.source_completeness["external_events"] = "unavailable"
        subject.world.time.after(60, subject.service.source_completeness.clear)

    monkeypatch.setattr(CaseSession, "require_lasting_recovery", look_while_a_source_is_gone)
    assert subject.run("ecs_task_kill").overall == "pass"


def test_a_scheduled_check_answers_for_itself_and_is_no_missing_source():
    subject = lab()
    subject.service.source_completeness["self-check.alert-delivery-sinks"] = "unavailable"
    assert subject.run("ecs_task_kill").overall == "pass"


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
