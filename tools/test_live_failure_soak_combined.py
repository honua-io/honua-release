"""An image passes only on every soak it ever had: a red one is set aside on evidence only, and always shown."""

from __future__ import annotations

from dataclasses import replace
import json

import pytest

from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak import command
from tools.live_failure_suite.soak.candidate_runs import ImageRuns, NotCounted, PartAttempt, install_id
from tools.live_failure_suite.soak.combined import SHARED_FACTS, ImageVerdict, Question, parse_grounds
from tools.live_failure_suite.soak.coverage import LEAST_PROVEN_OVERLAPS, faults_for
from tools.live_failure_suite.soak.faults import HARD_WORKER_DEATH
from tools.live_failure_suite.soak.plan import SoakPlan, SoakRequest
from tools.live_failure_suite.soak.report import SoakRun, render_markdown, with_teardown
from tools.live_failure_suite.soak.verdict_page import render_verdict

HA = StackVariant.HIGH_AVAILABILITY
DIGEST = "sha256:" + "a" * 64
FIX = "f" * 40
DELETED = {"nothingLeft": True, "left": []}
INJECTIONS = [{"fault": name, "outcome": "healed", "overlapping": False} for name in faults_for(HA)] + [
    {"fault": "bad_config_push", "outcome": "healed", "overlapping": True}] * LEAST_PROVEN_OVERLAPS
OF_PART = {1: INJECTIONS[:5], 2: INJECTIONS[5:]}
REFUSED = "injection 1 (ecs_task_kill) rig_fault: AWS refused the suite's own role a call"
FALSE_ALARM = "injection 2 (bad_config_push) failed: an alarm this fault does not explain: x"
LOST = "3 acknowledged writes are missing"
# What a run records when a refused call is all that went wrong.
RED = {"overall": "fail", "exitCode": 1, "reasons": [REFUSED], "rigReasons": [REFUSED],
       "refusedCalls": [{"called": "logs filter-log-events", "code": "AccessDenied", "at": "t", "refusal": "r"}]}
# What a run records when the soak itself may have been wrong.
MISJUDGED = {"overall": "fail", "exitCode": 1, "reasons": [FALSE_ALARM], "soakReasons": [FALSE_ALARM]}


class FakeCode:
    @staticmethod
    def why_no_correction(commit: str, tested: tuple[str, str]) -> str:
        return "" if (commit, *tested) == (FIX, "c1", "c2") else "it corrected nothing"


def attempt(part: int, run_id: int = 20, number: int = 1, **facts) -> PartAttempt:
    commit = "c2" if run_id == 20 else "c1"
    empty = SoakRun(SoakPlan(SoakRequest(1, 120, HA, part), (), 2, commit, "code")).summary()
    token = f"{install_id(run_id, part)}-{number}"
    summary = {**empty, "reasons": [], "soakReasons": [], "injections": OF_PART.get(part, []), "overall": "incomplete",
               "exitCode": 2, "ledger": {"acknowledgedWrites": 9}, "runToken": token, "serverDigest": DIGEST,
               "stackName": f"honua-gate-{install_id(run_id, part)}", "teardown": DELETED, **facts}
    return PartAttempt(run_id, commit, part, number, DIGEST, True, False, (), summary)


GOOD = [attempt(1), attempt(2)]


def verdict_on(*attempts: PartAttempt, runs: dict | None = None, **said) -> dict:
    return ImageVerdict(Question(20, **said), ImageRuns(list(attempts), **(runs or {})), FakeCode()).to_dict()


def excusing(*tokens: str) -> dict[str, dict[str, str]]:
    return {"excuses": {token: "the role lacked a grant" for token in tokens}}


def correcting(token: str, commit: str = FIX) -> dict[str, dict[str, str]]:
    return {"corrections": {token: commit}}


def why_not(verdict: dict) -> str:
    assert (verdict["overall"], verdict["exitCode"]) == ("fail", 1), verdict
    return "; ".join(verdict["reasons"])


def test_all_parts_of_a_run_pass_together_and_every_attempt_is_listed():
    verdict = verdict_on(*GOOD)
    assert (verdict["overall"], verdict["exitCode"]) == ("pass", 0), verdict
    assert [(item["attempt"], item["stackName"], item["teardown"]) for item in verdict["attempts"]] == [
        ("2001-1", "honua-gate-2001", DELETED), ("2002-1", "honua-gate-2002", DELETED)]
    assert verdict["overlaps"]["proven"] == LEAST_PROVEN_OVERLAPS and verdict["notCovered"]
    assert "**PASS**" in render_verdict(verdict)


def test_a_missing_part_is_no_pass():
    alone = verdict_on(GOOD[0])
    assert (alone["overall"], alone["exitCode"]) == ("incomplete", 2)
    assert "parts not proven: 2" in alone["missingProof"]
    assert "no part of run 20" in why_not(verdict_on())


@pytest.mark.parametrize("red", [attempt(1, 10, **RED), attempt(1, 10, **MISJUDGED), attempt(1, 10, reasons=[LOST])])
def test_a_red_attempt_counts_against_the_image_in_any_run_and_at_any_commit(red):
    verdict = verdict_on(red, *GOOD)
    assert f"attempt 1001-1: {red.summary['reasons'][0]}" in why_not(verdict)
    assert "| red |" in render_verdict(verdict)


def test_a_part_that_ran_again_after_a_refused_call_passes_with_the_evidence_of_its_first_attempt():
    red, again = attempt(1, **RED), attempt(1, number=2)
    assert "attempt 2001-1" in why_not(verdict_on(red, again, GOOD[1]))
    verdict = verdict_on(red, again, GOOD[1], **excusing("2001-1"))
    assert verdict["overall"] == "pass", verdict
    shown = verdict["attempts"][0]
    assert (shown["result"], shown["problems"]) == ("excused", [REFUSED, "its own verdict is fail"])
    assert shown["refusedCalls"] == RED["refusedCalls"]


@pytest.mark.parametrize("second, said", [
    (RED, excusing("901-1", "1001-1")), (MISJUDGED, {**excusing("901-1"), **correcting("1001-1")})])
def test_a_second_attempt_of_a_part_that_is_set_aside_is_one_too_many_on_any_ground(second, said):
    red = [attempt(1, 9, **RED), attempt(1, 10, **second)]
    assert "part 1 has 2 attempts set aside" in why_not(verdict_on(*red, *GOOD, **said))


def test_each_part_may_have_one_attempt_set_aside():
    other_part = [attempt(1, 9, **RED), attempt(2, 10, **RED)]
    assert verdict_on(*other_part, *GOOD, **excusing("901-1", "1002-1"))["overall"] == "pass"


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
    verdict = verdict_on(attempt(1, 10, **{**RED, **facts}), *GOOD, **excusing("1001-1"))
    assert "no refusal of AWS explains this" in why_not(verdict)


@pytest.mark.parametrize("changed", [
    {"summary": None}, {"is_finished": False}, {"failed_steps": ("Create the experiments",)}])
def test_an_attempt_without_a_whole_record_of_its_own_is_never_excused(changed):
    red = replace(attempt(1, 10, **RED), **changed)
    assert "no refusal of AWS explains this" in why_not(verdict_on(red, *GOOD, **excusing("1001-1")))


def test_an_attempt_the_soak_misjudged_is_set_aside_only_by_the_commit_that_corrected_the_soak():
    red = attempt(1, 10, **MISJUDGED)
    verdict = verdict_on(red, *GOOD, **correcting("1001-1"))
    assert verdict["overall"] == "pass" and verdict["attempts"][0]["result"] == "corrected"
    assert "it corrected nothing" in why_not(verdict_on(red, *GOOD, **correcting("1001-1", "0" * 40)))


@pytest.mark.parametrize("facts", [
    {"reasons": [FALSE_ALARM, LOST]}, {"soakReasons": []}, {"ledger": None}, {"runToken": "99-1"}])
def test_no_correction_of_the_soak_answers_for_the_image(facts):
    verdict = verdict_on(attempt(1, 10, **{**MISJUDGED, **facts}), *GOOD, **correcting("1001-1"))
    assert "only a new image can answer it" in why_not(verdict)


@pytest.mark.parametrize("facts, is_answered", [
    ({"summary": None, "never_soaked": True, "failed_steps": ("Create the install",)}, True),
    ({"failed_steps": ("Create the experiments",)}, True),
    ({"summary": None}, False),
    ({"is_finished": False}, False),
    ({"summary": None, "never_soaked": True, "is_finished": False}, False)])
def test_a_soak_without_a_record_is_corrected_only_when_it_never_injected_a_fault(facts, is_answered):
    verdict = verdict_on(replace(attempt(1, 10, **MISJUDGED), **facts), *GOOD, **correcting("1001-1"))
    assert (verdict["overall"] == "pass") is is_answered, verdict["reasons"]


@pytest.mark.parametrize("facts, problem", [
    ({"overall": "fail"}, "its own verdict is fail"),
    ({"ledger": None}, "not verified"),
    ({"teardown": None}, "not proven to be deleted"),
    ({"runToken": "99-1"}, "belongs to another run"),
    ({"schema": "another"}, "belongs to another run"),
    ({"commit": "another"}, "belongs to another run"),
    ({"part": 1}, "belongs to another run"),
    ({"serverDigest": "sha256:" + "b" * 64}, "belongs to another run"),
])
def test_a_summary_without_reasons_is_not_believed_by_itself(facts, problem):
    other = replace(GOOD[1], summary={**GOOD[1].summary, **facts})
    assert problem in why_not(verdict_on(GOOD[0], other))


def test_a_soak_that_ended_before_it_read_its_install_is_still_its_own():
    red = attempt(1, 10, **{**RED, "serverDigest": ""})
    assert verdict_on(red, *GOOD, **excusing("1001-1"))["overall"] == "pass"


def test_an_attempt_that_still_runs_does_not_count_yet():
    assert "it has not finished" in why_not(verdict_on(GOOD[0], replace(GOOD[1], is_finished=False)))


def test_a_part_the_soak_does_not_have_is_refused():
    assert "out of range" in why_not(verdict_on(*GOOD, attempt(3)))


def test_a_good_part_may_run_again_only_in_another_run():
    assert "part 1 of run 20 ran again although" in why_not(verdict_on(*GOOD, attempt(1, number=2)))
    assert verdict_on(*GOOD, attempt(1, 10))["overall"] == "pass"


def test_the_good_parts_of_another_run_prove_nothing_here():
    assert verdict_on(GOOD[0], attempt(2, 10))["overall"] == "incomplete"


@pytest.mark.parametrize("name", ["seed", "minutes", "stackVariant", "parts", "catalogue", "codeDigest"])
@pytest.mark.parametrize("red", [{}, RED])
def test_parts_of_different_soaks_are_not_added_up(name, red):
    assert name in SHARED_FACTS
    verdict = verdict_on(*GOOD, attempt(2, number=2, **{**red, name: 99}), **excusing("2002-2"))
    assert f"differ in {name}" in why_not(verdict)


def test_runs_that_may_be_missing_fail_the_verdict():
    assert "GitHub counts 9 runs" in why_not(verdict_on(*GOOD, runs={"gaps": ["GitHub counts 9 runs, but 8 were read"]}))


def test_what_did_not_count_is_listed_and_counted_with_its_reason_and_actor():
    entry = NotCounted(19, 1, 2, "c1", "someone", "cancelled", "it ended before its first step")
    verdict = verdict_on(*GOOD, runs={"not_counted": [entry]})
    assert verdict["overall"] == "pass" and verdict["notCounted"] == [entry.to_dict()]
    page = render_verdict(verdict)
    assert "Runs that tested nothing: 1." in page
    assert "| 19 | 2 | 1 | someone | cancelled | it ended before its first step |" in page
    assert "Runs that tested nothing: 0" in render_verdict(verdict_on(*GOOD))


def test_the_page_shows_what_was_said_for_each_red_attempt_and_by_whom():
    red = attempt(1, 9, **RED), attempt(2, 10, **MISJUDGED)
    verdict = verdict_on(*red, *GOOD, **excusing("901-1"), **correcting("1002-1"))
    page = render_verdict({**verdict, "decision": {"triggeringActor": "someone"}})
    assert "- Attempt 901-1 of run 9, to be proven by run 20, according to someone: AWS refused a call: the role lacked a grant" in page
    assert f"- Attempt 1002-1 of run 10, to be proven by run 20, according to someone: the soak was corrected by {FIX}" in page


def test_nothing_may_claim_a_hard_worker_death_no_soak_can_inject():
    assert verdict_on(*GOOD, claims=("worker_killed_mid_job",))["overall"] == "pass"
    claimed = verdict_on(*GOOD, claims=(HARD_WORKER_DEATH,))
    assert "hard_worker_death is claimed" in why_not(claimed) and "NOT covered" in claimed["notices"][0]
    assert "Hard worker death is NOT covered" in render_markdown({**GOOD[0].summary, "injections": []})


def test_a_ground_belongs_to_an_attempt_of_this_image():
    assert parse_grounds("\n10-1= throttled\n", "evidence") == {"10-1": "throttled"}
    with pytest.raises(ValueError, match="10-1 needs evidence"):
        parse_grounds("10-1=", "evidence")
    for said in (excusing("99-1"), correcting("99-1")):
        with pytest.raises(ValueError, match="no soak attempt of this image is 99-1"):
            verdict_on(*GOOD, **said)


def test_an_install_that_is_not_proven_gone_turns_its_part_red(tmp_path):
    good = {**GOOD[0].summary, "teardown": None}
    assert with_teardown(good, DELETED)["overall"] == "incomplete"
    (tmp_path / "summary.json").write_text(json.dumps(good), encoding="utf-8")
    (tmp_path / "teardown.json").write_text('{"nothingLeft": false, "left": ["a database"]}', encoding="utf-8")
    assert command.main(["record-teardown", "--out", str(tmp_path)]) == 0
    recorded = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert (recorded["overall"], recorded["exitCode"], recorded["leftBehind"]) == ("fail", 1, "a database")
    assert command.main(["check", "--out", str(tmp_path)]) == 1
    assert "left no report" in with_teardown(good, None)["leftBehind"]


@pytest.mark.parametrize("facts, code", [
    ({}, 0), ({"overall": "pass"}, 0), ({"overall": "fail"}, 1), ({"teardown": {"nothingLeft": False}}, 1),
    ({"teardown": None}, 1)])
def test_the_job_of_a_part_is_green_when_nothing_failed(facts, code, tmp_path):
    (tmp_path / "summary.json").write_text(json.dumps({**GOOD[0].summary, **facts}), encoding="utf-8")
    assert command.main(["check", "--out", str(tmp_path)]) == code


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
    asked, red = [], attempt(1, 10, **RED)
    monkeypatch.setattr(command, "read_image_runs", lambda digest, source: (
        asked.append((digest, source.asking_run_number)) or ImageRuns([red, *GOOD])))
    asked_for = ["--server-image", f"registry.example.invalid/honua@{DIGEST}", "--run-id", "20"]
    said = ["--rig-faults", "1001-1=the role lacked a grant\n"]
    assert command.main(["combine", *asked_for, *said, "--out", str(tmp_path)]) == code
    text = (tmp_path / "soak-verdict.json").read_text(encoding="utf-8")
    verdict, is_verdict = json.loads(text), overall == "pass"
    assert verdict["overall"] == overall and verdict["excuses"] == {"1001-1": "the role lacked a grant"}
    assert asked == [(DIGEST, 20 if is_verdict else None)] and "registry.example" not in text
    assert (verdict["decision"] or {}).get("triggeringActor") == ("someone-else" if is_verdict else None)
    assert is_verdict or verdict["wouldBe"] == "pass"
