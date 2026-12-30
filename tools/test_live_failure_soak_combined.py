"""A candidate passes only on every soak it ever had: a red one is excused once at most, and always shown."""

from __future__ import annotations

from dataclasses import replace
import json

import pytest

from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak import command
from tools.live_failure_suite.soak.candidate_runs import Candidate, CandidateRuns, PartAttempt
from tools.live_failure_suite.soak.combined import (
    SHARED_FACTS, Excuse, Question, combine_attempts, render_verdict)
from tools.live_failure_suite.soak.coverage import LEAST_PROVEN_OVERLAPS, faults_for
from tools.live_failure_suite.soak.faults import HARD_WORKER_DEATH
from tools.live_failure_suite.soak.plan import SoakPlan, SoakRequest
from tools.live_failure_suite.soak.report import SoakRun, render_markdown, with_teardown

HA = StackVariant.HIGH_AVAILABILITY
CANDIDATE = Candidate("registry.example.invalid/honua@sha256:" + "a" * 64, "c1")
DELETED = {"nothingLeft": True, "left": []}
INJECTIONS = [{"fault": name, "outcome": "healed", "overlapping": False} for name in faults_for(HA)] + [
    {"fault": "bad_config_push", "outcome": "healed", "overlapping": True}] * LEAST_PROVEN_OVERLAPS
OF_PART = {1: INJECTIONS[:5], 2: INJECTIONS[5:]}
REFUSED = "injection 1 (ecs_task_kill) rig_fault: AWS refused the suite's own role a call"
# What a run records when a refused call is all that went wrong.
RED = {"overall": "fail", "exitCode": 1, "reasons": [REFUSED], "rigReasons": [REFUSED],
       "refusedCalls": [{"called": "logs filter-log-events", "code": "AccessDenied", "at": "t", "refusal": "r"}]}


def attempt(part: int, run_id: int, campaign: str = "rc3", **facts) -> PartAttempt:
    empty = SoakRun(SoakPlan(SoakRequest(1, 120, HA, part), (), parts=2, commit=CANDIDATE.commit)).summary()
    summary = {**empty, "reasons": [], "injections": OF_PART.get(part, []), "overall": "incomplete", "exitCode": 2,
               "ledger": {"acknowledgedWrites": 9}, "campaign": campaign, "runToken": f"{run_id}-1",
               "serverImage": CANDIDATE.image, "stackName": f"honua-gate-{run_id}", "teardown": DELETED, **facts}
    return PartAttempt(run_id, 1, campaign, part, CANDIDATE, True, (), summary)


GOOD = [attempt(1, 11), attempt(2, 12)]


def verdict_on(*attempts: PartAttempt, excused: tuple[str, ...] = (), claims: tuple[str, ...] = (), **runs) -> dict:
    question = Question("rc3", [Excuse(token, "the role lacked a grant") for token in excused], claims)
    return combine_attempts(question, CandidateRuns(attempts, **runs))


def why_not(verdict: dict) -> str:
    assert (verdict["overall"], verdict["exitCode"]) == ("fail", 1), verdict
    return "; ".join(verdict["reasons"])


def test_all_parts_of_a_campaign_pass_together_and_every_attempt_is_listed():
    verdict = verdict_on(*GOOD)
    assert (verdict["overall"], verdict["exitCode"]) == ("pass", 0), verdict
    assert [(item["attempt"], item["stackName"], item["teardown"]) for item in verdict["attempts"]] == [
        ("11-1", "honua-gate-11", DELETED), ("12-1", "honua-gate-12", DELETED)]
    assert verdict["overlaps"]["proven"] == LEAST_PROVEN_OVERLAPS and verdict["notCovered"]
    assert "**PASS**" in render_verdict(verdict)


def test_a_missing_part_is_no_pass():
    alone = verdict_on(GOOD[0])
    assert (alone["overall"], alone["exitCode"]) == ("incomplete", 2)
    assert "parts not proven: 2" in alone["missingProof"]
    assert "no part of campaign rc3" in why_not(verdict_on())


@pytest.mark.parametrize("campaign", ["rc3", "first"])
def test_a_red_attempt_counts_under_any_campaign_name(campaign):
    verdict = verdict_on(attempt(1, 10, campaign, **RED), *GOOD)
    assert f"campaign {campaign}, part 1, attempt 10-1: {REFUSED}" in why_not(verdict)
    assert "| red |" in render_verdict(verdict)


@pytest.mark.parametrize("campaign", ["rc3", "first"])
def test_one_attempt_that_only_a_refused_call_made_red_is_excused_and_shown(campaign):
    verdict = verdict_on(attempt(1, 10, campaign, **RED), *GOOD, excused=("10-1",))
    assert verdict["overall"] == "pass", verdict
    shown = verdict["attempts"][0]
    assert (shown["excuse"], shown["problems"]) == ("the role lacked a grant", [REFUSED, "its own verdict is fail"])
    assert shown["refusedCalls"] == RED["refusedCalls"] and "| excused |" in render_verdict(verdict)


def test_a_second_red_attempt_of_a_part_is_not_excused_under_another_name_either():
    red = [attempt(1, 9, "first", **RED), attempt(1, 10, **RED)]
    assert "part 1 has 2 red attempts" in why_not(verdict_on(*red, *GOOD, excused=("9-1", "10-1")))


@pytest.mark.parametrize("facts", [
    {"reasons": [REFUSED, "ops-inbox entries appeared outside every case: licence-expired"]},
    {"rigReasons": []},
    {"reasons": [], "rigReasons": []},
    {"refusedCalls": []},
    {"teardown": {"nothingLeft": False, "left": ["a database"]}},
    {"ledger": None},
    {"runToken": "99-1"},
])
def test_nothing_excuses_a_problem_that_no_refused_call_explains(facts):
    verdict = verdict_on(attempt(1, 10, **{**RED, **facts}), *GOOD, excused=("10-1",))
    assert "no refusal of AWS explains this" in why_not(verdict)


@pytest.mark.parametrize("changed", [
    {"summary": None}, {"is_finished": False}, {"failed_steps": ("Create the experiments",)}])
def test_an_attempt_without_a_whole_record_of_its_own_is_never_excused(changed):
    red = replace(attempt(1, 10, **RED), **changed)
    assert "no refusal of AWS explains this" in why_not(verdict_on(red, *GOOD, excused=("10-1",)))


@pytest.mark.parametrize("facts, problem", [
    ({"overall": "fail"}, "its own verdict is fail"),
    ({"ledger": None}, "not verified"),
    ({"teardown": None}, "not proven to be deleted"),
    ({"runToken": "99-1"}, "belongs to another run"),
    ({"schema": "another"}, "belongs to another run"),
    ({"commit": "another"}, "belongs to another run"),
    ({"campaign": "another"}, "belongs to another run"),
    ({"part": 1}, "belongs to another run"),
    ({"serverImage": "honua@sha256:" + "b" * 64}, "belongs to another run"),
])
def test_a_summary_without_reasons_is_not_believed_by_itself(facts, problem):
    other = replace(GOOD[1], summary={**GOOD[1].summary, **facts})
    assert problem in why_not(verdict_on(GOOD[0], other))


def test_an_attempt_that_still_runs_does_not_count_yet():
    assert "it has not finished" in why_not(verdict_on(GOOD[0], replace(GOOD[1], is_finished=False)))


def test_a_part_the_soak_does_not_have_is_refused():
    assert "out of range" in why_not(verdict_on(*GOOD, attempt(3, 13)))


def test_a_good_part_may_run_again_only_in_another_campaign():
    assert "although an attempt of it was good" in why_not(verdict_on(*GOOD, attempt(1, 13)))
    assert verdict_on(*GOOD, attempt(1, 13, "second"))["overall"] == "pass"


def test_the_good_parts_of_another_campaign_prove_nothing_here():
    assert verdict_on(GOOD[0], attempt(2, 12, "second"))["overall"] == "incomplete"


@pytest.mark.parametrize("name", ["seed", "minutes", "stackVariant", "parts", "catalogue"])
@pytest.mark.parametrize("red", [{}, RED])
def test_parts_of_different_soaks_are_not_added_up(name, red):
    assert name in SHARED_FACTS
    verdict = verdict_on(*GOOD, attempt(2, 13, **{**red, name: 99}), excused=("13-1",))
    assert f"differ in {name}" in why_not(verdict)


def test_runs_that_may_be_missing_fail_the_verdict():
    assert "GitHub counts 9 runs" in why_not(verdict_on(*GOOD, gaps=("GitHub counts 9 runs, but 8 were read",)))


def test_the_same_image_at_another_commit_is_listed_and_said_not_to_count():
    red = replace(attempt(1, 5, **{**RED, "commit": "c0"}), candidate=replace(CANDIDATE, commit="c0"))
    verdict = verdict_on(*GOOD, of_other_commits=(red,))
    assert verdict["overall"] == "pass"
    assert "another candidate and starts clean" in verdict["notices"][-1]
    assert "1 soak attempts at other commits, 1 of them with problems" in verdict["notices"][-1]
    assert verdict["sameImageAtOtherCommits"][0]["problems"][0] == REFUSED


def test_nothing_may_claim_a_hard_worker_death_no_soak_can_inject():
    assert verdict_on(*GOOD, claims=("worker_killed_mid_job",))["overall"] == "pass"
    claimed = verdict_on(*GOOD, claims=(HARD_WORKER_DEATH,))
    assert "hard_worker_death is claimed" in why_not(claimed) and "NOT covered" in claimed["notices"][0]
    assert "Hard worker death is NOT covered" in render_markdown({**GOOD[0].summary, "injections": []})


def test_an_excuse_needs_its_evidence_and_an_attempt_of_this_candidate():
    assert Excuse.parse("10-1= throttled") == Excuse("10-1", "throttled")
    with pytest.raises(ValueError, match="needs its evidence"):
        Excuse.parse("10-1=")
    with pytest.raises(ValueError, match="no soak attempt of this candidate is 99-1"):
        verdict_on(*GOOD, excused=("99-1",))


def test_an_install_that_is_not_proven_gone_turns_its_part_red(tmp_path):
    good = {**GOOD[0].summary, "teardown": None}
    assert with_teardown(good, DELETED)["overall"] == "incomplete"
    (tmp_path / "summary.json").write_text(json.dumps(good), encoding="utf-8")
    (tmp_path / "teardown.json").write_text('{"nothingLeft": false, "left": ["a database"]}', encoding="utf-8")
    assert command.main(["record-teardown", "--out", str(tmp_path)]) == 0
    recorded = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert (recorded["overall"], recorded["exitCode"]) == ("fail", 1) and "a database" in recorded["reasons"][-1]
    assert "left no report" in with_teardown(good, None)["reasons"][-1]


WORKFLOW_RUN = {
    "GITHUB_WORKFLOW_REF": "honua-io/honua-release/.github/workflows/live-failure-suite.yml@refs/heads/trunk",
    "GITHUB_ACTOR": "someone", "GITHUB_TRIGGERING_ACTOR": "someone-else", "GITHUB_RUN_ID": "50",
    "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_NUMBER": "20", "GITHUB_SHA": "c1"}


@pytest.mark.parametrize("reference, overall, code", [
    (WORKFLOW_RUN["GITHUB_WORKFLOW_REF"], "pass", 0),
    (WORKFLOW_RUN["GITHUB_WORKFLOW_REF"].replace("trunk", "a-branch"), "not_a_verdict", 2),
    ("", "not_a_verdict", 2)])
def test_only_the_workflow_on_trunk_gives_a_verdict_and_records_who_asked(
        reference, overall, code, monkeypatch, tmp_path):
    for name, value in {**WORKFLOW_RUN, "GITHUB_WORKFLOW_REF": reference}.items():
        monkeypatch.setenv(name, value)
    asked = []
    red = attempt(1, 10, **RED)
    monkeypatch.setattr(command, "read_candidate", lambda candidate, source: (
        asked.append((candidate.image, candidate.commit, source.asking_run_number)) or CandidateRuns((red, *GOOD))))
    asked_for = ["--server-image", CANDIDATE.image, "--commit", CANDIDATE.commit, "--campaign", "rc3"]
    assert command.main(["combine", *asked_for, "--rig-faults", "10-1=the role lacked a grant\n", "--out", str(tmp_path)]) == code
    verdict = json.loads((tmp_path / "soak-verdict.json").read_text(encoding="utf-8"))
    assert verdict["overall"] == overall and verdict["attempts"][0]["excuse"] == "the role lacked a grant"
    is_verdict = overall == "pass"
    assert asked == [(CANDIDATE.image, CANDIDATE.commit, 20 if is_verdict else None)]
    assert (verdict["decision"] or {}).get("triggeringActor") == ("someone-else" if is_verdict else None)
    assert is_verdict or verdict["wouldBe"] == "pass"
