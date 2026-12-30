"""A soak passes only on every run of its campaign: a red one is excused once at most, and always shown."""

from __future__ import annotations

import argparse
import io
import json
import zipfile

import pytest

from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak.campaign import DELETION_STEP, VERDICT_STEPS, PartAttempt, RunSource, read_campaign
from tools.live_failure_suite.soak.combined import SHARED_FACTS, Excuse, combine_attempts
from tools.live_failure_suite.soak.command import main
from tools.live_failure_suite.soak.coverage import LEAST_PROVEN_OVERLAPS, faults_for
from tools.live_failure_suite.soak.faults import HARD_WORKER_DEATH
from tools.live_failure_suite.soak.plan import SoakPlan, SoakRequest
from tools.live_failure_suite.soak.report import SoakRun, render_markdown, with_teardown

HA = StackVariant.HIGH_AVAILABILITY
DELETED = {"nothingLeft": True, "left": []}
INJECTIONS = [{"fault": name, "outcome": "healed", "overlapping": False} for name in faults_for(HA)] + [
    {"fault": "bad_config_push", "outcome": "healed", "overlapping": True}] * LEAST_PROVEN_OVERLAPS
OF_PART = {1: INJECTIONS[:5], 2: INJECTIONS[5:]}


def part_summary(part: int, token: str, **facts) -> dict:
    empty = SoakRun(SoakPlan(SoakRequest(1, 120, HA, part), (), parts=2)).summary()
    return {**empty, "reasons": [], "injections": OF_PART.get(part, []), "overall": "incomplete", "exitCode": 2,
            "ledger": {"acknowledgedWrites": 9}, "campaign": "rc3", "runToken": token,
            "stackName": f"honua-gate-{token.split('-')[0]}", "teardown": DELETED, **facts}


def attempt(part: int, run_id: int, **facts) -> PartAttempt:
    return PartAttempt(run_id, 1, part, True, (), part_summary(part, f"{run_id}-1", **facts))


GOOD = [attempt(1, 11), attempt(2, 12)]
RED = {"overall": "fail", "exitCode": 1, "reasons": ["AWS refused a call"]}


def test_all_parts_of_a_campaign_pass_together_and_every_attempt_is_listed():
    combined = combine_attempts(GOOD)
    assert (combined["overall"], combined["exitCode"]) == ("pass", 0), combined
    assert [(item["attempt"], item["stackName"], item["teardown"]) for item in combined["attempts"]] == [
        ("11-1", "honua-gate-11", DELETED), ("12-1", "honua-gate-12", DELETED)]
    assert combined["overlaps"]["proven"] == LEAST_PROVEN_OVERLAPS and combined["notCovered"]


def test_a_missing_part_is_no_pass():
    alone = combine_attempts(GOOD[:1])
    assert (alone["overall"], alone["exitCode"]) == ("incomplete", 2)
    assert "parts not proven: 2" in alone["missingProof"]
    assert combine_attempts([])["overall"] == "fail"


def test_a_red_attempt_fails_the_soak_although_a_later_one_was_good():
    combined = combine_attempts([attempt(1, 10, **RED), *GOOD])
    assert combined["overall"] == "fail" and "attempt 10-1: AWS refused a call" in combined["reasons"][0]


def test_one_red_attempt_that_the_rig_caused_is_excused_and_shown():
    combined = combine_attempts([attempt(1, 10, **RED), *GOOD], [Excuse("10-1", "throttled, see the log")])
    assert combined["overall"] == "pass"
    assert combined["attempts"][0]["rigFault"] == "throttled, see the log" and combined["attempts"][0]["problems"]


def test_a_second_red_attempt_of_a_part_is_not_excused():
    red = [attempt(1, 9, **RED), attempt(1, 10, **RED)]
    combined = combine_attempts([*red, *GOOD], [Excuse("9-1", "throttled"), Excuse("10-1", "throttled")])
    assert combined["overall"] == "fail" and "part 1 has 2 red attempts" in combined["reasons"][0]


@pytest.mark.parametrize("facts", [
    {"injections": [{"fault": "ecs_task_kill", "outcome": "failed", "overlapping": False}]},
    {"injections": [{"fault": "ecs_task_kill", "outcome": "inconclusive", "overlapping": False}]},
    {"sweepProblems": ["a write was lost"]},
    {"teardown": {"nothingLeft": False, "left": ["a database"]}},
])
def test_no_rig_fault_excuses_what_the_product_or_the_clean_up_did(facts):
    combined = combine_attempts([attempt(1, 10, **{**RED, **facts}), *GOOD], [Excuse("10-1", "throttled")])
    assert combined["overall"] == "fail" and "no rig fault explains this" in combined["reasons"][0]


def test_an_attempt_that_ended_before_its_soak_is_excused_only_when_its_install_is_gone():
    excuse = [Excuse("10-1", "no capacity")]
    before_soak = PartAttempt(10, 1, 1, True, ("Create the install",), None)
    assert combine_attempts([before_soak, *GOOD])["overall"] == "fail"
    assert combine_attempts([before_soak, *GOOD], excuse)["overall"] == "pass"
    left_behind = PartAttempt(10, 1, 1, True, (DELETION_STEP,), None)
    assert combine_attempts([left_behind, *GOOD], excuse)["overall"] == "fail"
    running = PartAttempt(10, 1, 1, False, (), None)
    assert combine_attempts([running, *GOOD], excuse)["overall"] == "fail"


@pytest.mark.parametrize("facts, problem", [
    ({"overall": "fail"}, "its own verdict is fail"),
    ({"ledger": None}, "not verified"),
    ({"teardown": None}, "not proven to be deleted"),
    ({"runToken": "99-1"}, "belongs to another run"),
    ({"schema": "another"}, "belongs to another run"),
])
def test_a_summary_without_reasons_is_not_believed_by_itself(facts, problem):
    combined = combine_attempts([GOOD[0], attempt(2, 12, **facts)])
    assert combined["overall"] == "fail" and problem in combined["reasons"][0]


def test_a_part_the_soak_does_not_have_is_refused():
    combined = combine_attempts([*GOOD, attempt(3, 13)])
    assert combined["overall"] == "fail" and "out of range" in combined["reasons"][0]


def test_an_attempt_that_still_runs_does_not_count_yet():
    running = PartAttempt(12, 1, 2, False, (), GOOD[1].summary)
    combined = combine_attempts([GOOD[0], running])
    assert combined["overall"] == "fail" and "it has not finished" in combined["reasons"][0]


def test_a_good_part_may_not_run_again():
    combined = combine_attempts([*GOOD, attempt(1, 13)])
    assert combined["overall"] == "fail" and "although an attempt of it was good" in combined["reasons"][0]


@pytest.mark.parametrize("name", [name for name in SHARED_FACTS if name not in ("schema", "parts")])
def test_parts_of_different_soaks_are_not_added_up(name):
    combined = combine_attempts([GOOD[0], attempt(2, 12, **{name: "another"})])
    assert combined["overall"] == "fail" and f"differ in {name}" in " ".join(combined["reasons"])


def test_nothing_may_claim_a_hard_worker_death_no_soak_can_inject():
    assert combine_attempts(GOOD, claims=["worker_killed_mid_job"])["overall"] == "pass"
    claimed = combine_attempts(GOOD, claims=[HARD_WORKER_DEATH])
    assert claimed["overall"] == "fail" and "hard_worker_death is claimed" in claimed["reasons"][0]
    assert "NOT covered" in claimed["notices"][0]
    assert "Hard worker death is NOT covered" in render_markdown({**GOOD[0].summary, "injections": []})


def test_an_excuse_needs_its_evidence_and_an_attempt_of_this_campaign():
    assert Excuse.parse("10-1=throttled") == Excuse("10-1", "throttled")
    with pytest.raises(argparse.ArgumentTypeError, match="needs its evidence"):
        Excuse.parse("10-1=")
    with pytest.raises(ValueError, match="no attempt of this campaign is 99-1"):
        combine_attempts(GOOD, [Excuse("99-1", "throttled")])


def test_an_install_that_is_not_proven_gone_turns_its_part_red(tmp_path):
    good = part_summary(1, "11-1", teardown=None)
    assert with_teardown(good, DELETED)["overall"] == "incomplete"
    (tmp_path / "summary.json").write_text(json.dumps(good), encoding="utf-8")
    (tmp_path / "teardown.json").write_text('{"nothingLeft": false, "left": ["a database"]}', encoding="utf-8")
    assert main(["record-teardown", "--out", str(tmp_path)]) == 0
    recorded = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert (recorded["overall"], recorded["exitCode"]) == ("fail", 1) and "a database" in recorded["reasons"][-1]
    assert "left no report" in with_teardown(good, None)["reasons"][-1]


class FakeGitHub:
    """Two attempts of part 1, one run of part 2, and runs of others."""

    def __init__(self) -> None:
        self.runs = [self.run(11, "Soak rc3, part 1", run_attempt=2), self.run(12, "Soak rc3, part 2"),
                     self.run(13, "Soak renamed, part 1"), self.run(14, "Soak older, part 1", head_sha="old"),
                     *(self.run(number, "Live failure suite (core / standard)") for number in range(100, 200))]

    @staticmethod
    def run(number: int, title: str, **facts) -> dict:
        return {"id": number, "display_title": title, "run_attempt": 1, "head_sha": "new", **facts}

    def read(self, path: str) -> dict:
        if "/workflows/" in path:
            page = int(path.rsplit("page=", 1)[1])
            return {"workflow_runs": self.runs[::-1][(page - 1) * 100:page * 100]}
        if "/jobs" in path:
            failed = [*VERDICT_STEPS, *([DELETION_STEP] if "/11/attempts/1/" in path else [])]
            return {"jobs": [{"status": "completed", "steps": [
                {"name": name, "conclusion": "failure"} for name in failed]}]}
        token = path.rsplit("live-failure-suite-", 1)[1]
        return {"artifacts": [{"id": token, "expired": token == "11-1"}]}

    def download(self, path: str) -> bytes:
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w") as archive:
            archive.writestr("summary.json", json.dumps({"runToken": path.split("/")[-2]}))
        return content.getvalue()


def test_a_campaign_is_every_attempt_of_every_run_that_carries_its_name():
    github = FakeGitHub()
    attempts, others = read_campaign("rc3", RunSource("owner/repo", github.read, github.download))
    assert sorted(item.token for item in attempts) == ["11-1", "11-2", "12-1"]
    by_token = {item.token: item for item in attempts}
    assert by_token["11-1"].summary is None and by_token["11-1"].failed_steps == (DELETION_STEP,)
    assert by_token["11-2"].summary == {"runToken": "11-2"} and by_token["11-2"].failed_steps == ()
    assert others == ["renamed"]
