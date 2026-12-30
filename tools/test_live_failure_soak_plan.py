"""The soak's plan is drawn from its seed alone, and its ledger tells a lost write from one nobody was promised."""

from __future__ import annotations

import pytest

from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak.command import LONGEST_SOAK_MINUTES, SHORTEST_SOAK_MINUTES, main
from tools.live_failure_suite.soak.combined import combine_parts
from tools.live_failure_suite.soak.coverage import LEAST_PROVEN_OVERLAPS, faults_for, missing_proof
from tools.live_failure_suite.soak.faults import FAULTS, HARD_WORKER_DEATH
from tools.live_failure_suite.soak.ledger import WriteLedger
from tools.live_failure_suite.soak.plan import SoakPlan, SoakRequest, draw_plan
from tools.live_failure_suite.soak.report import SoakRun, render_markdown

HA, STANDARD = StackVariant.HIGH_AVAILABILITY, StackVariant.STANDARD
SEEDS = range(60)
# Drawn from these three faults only, so that a change of the catalogue leaves it as it is.
RECORDED_FAULTS = tuple(FAULTS[name] for name in ("ecs_task_kill", "bad_config_push", "storage_nearly_full_alarm"))
RECORDED_DRAW = [
    ("ecs_task_kill", 101, False),
    ("storage_nearly_full_alarm", 30, False),
    ("bad_config_push", 53, False),
    ("bad_config_push", 94, True),
]


def plan_of(seed: int, variant: StackVariant = HA, minutes: float = LONGEST_SOAK_MINUTES, part: int = 1) -> SoakPlan:
    return draw_plan(SoakRequest(seed, minutes, variant, part))


def every_part(seed: int, variant: StackVariant, minutes: float) -> list[SoakPlan]:
    first = plan_of(seed, variant, minutes)
    return [first, *(plan_of(seed, variant, minutes, part) for part in range(2, first.parts + 1))]


def test_a_seed_draws_the_same_soak_every_time():
    assert plan_of(7).to_dict() == plan_of(7).to_dict()
    assert len({str(plan_of(seed).to_dict()["injections"]) for seed in SEEDS}) > len(SEEDS) / 2


def test_what_a_seed_draws_from_the_same_faults_never_changes():
    """A recorded seed must replay after an upgrade of Python too."""
    plan = draw_plan(SoakRequest(1, 120, STANDARD), RECORDED_FAULTS)
    assert [(item.fault.fault_id, item.pause_seconds, item.overlapping) for item in plan.injections] == RECORDED_DRAW


@pytest.mark.parametrize("variant", [HA, STANDARD])
@pytest.mark.parametrize("minutes", [SHORTEST_SOAK_MINUTES, LONGEST_SOAK_MINUTES])
def test_the_parts_of_every_soak_can_prove_all_that_a_pass_needs(variant, minutes):
    for seed in SEEDS:
        parts = every_part(seed, variant, minutes)
        injections = [item for plan in parts for item in plan.injections]
        assert {item.fault.fault_id for item in injections if not item.overlapping} == set(faults_for(variant))
        assert sum(item.overlapping for item in injections) >= LEAST_PROVEN_OVERLAPS
        for plan in parts:
            assert sum(item.fault.seconds + item.pause_seconds for item in plan.injections) <= minutes * 60
            flags = [item.overlapping for item in plan.injections]
            assert flags == sorted(flags) and True in flags
            assert [item.fault.fault_id for item in plan.injections].count("database_stopped") <= 1


def test_a_soak_too_short_for_a_fault_and_a_part_it_does_not_have_are_refused():
    with pytest.raises(ValueError, match="too short"):
        plan_of(1, minutes=60)
    with pytest.raises(ValueError, match="has parts 1 to"):
        plan_of(1, part=99)


def healed_everything(variant: StackVariant) -> list[dict]:
    alone = [{"fault": name, "outcome": "healed", "overlapping": False} for name in faults_for(variant)]
    return alone + [{"fault": "bad_config_push", "outcome": "healed", "overlapping": True}] * LEAST_PROVEN_OVERLAPS


def test_a_pass_needs_every_fault_and_enough_overlaps():
    injections = healed_everything(HA)
    assert missing_proof(HA, injections) == []
    assert "faults not proven: ecs_task_kill" in missing_proof(HA, injections[1:])[0]
    assert "2 of at least 3" in missing_proof(HA, injections[:-1])[0]
    healed_too_early = [{**item, "outcome": "not_overlapping"} if item["overlapping"] else item for item in injections]
    assert "0 of at least 3" in missing_proof(HA, healed_too_early)[0]


def part_summary(number: int, injections: list[dict], **facts) -> dict:
    empty = SoakRun(SoakPlan(SoakRequest(1, 120, HA, number), (), parts=2)).summary()
    return {**empty, "reasons": [], "injections": injections, **facts}


def test_the_parts_of_a_soak_are_judged_together():
    injections = healed_everything(HA)
    first, second = part_summary(1, injections[:5]), part_summary(2, injections[5:])
    assert combine_parts([first, second])["overall"] == "pass"
    alone = combine_parts([first])
    assert (alone["overall"], alone["exitCode"]) == ("incomplete", 2) and "parts not run: 2" in alone["missingProof"]
    assert combine_parts([first, {**second, "reasons": ["a write was lost"]}])["overall"] == "fail"


def test_nothing_may_claim_a_hard_worker_death_no_soak_can_inject():
    injections = healed_everything(HA)
    parts = [part_summary(1, injections[:5]), part_summary(2, injections[5:])]
    assert combine_parts(parts, ["worker_killed_mid_job"])["overall"] == "pass"
    claimed = combine_parts(parts, [HARD_WORKER_DEATH])
    assert claimed["overall"] == "fail" and "hard_worker_death is claimed" in claimed["reasons"][0]
    assert "NOT covered" in claimed["notices"][0]
    assert "Hard worker death is NOT covered" in render_markdown(part_summary(1, []))


def test_parts_of_different_soaks_are_not_added_up():
    first, second = part_summary(1, []), part_summary(2, [], serverImage="another")
    with pytest.raises(ValueError, match="differ in serverImage"):
        combine_parts([first, second])
    with pytest.raises(ValueError, match="more than once"):
        combine_parts([first, first])


def test_the_command_refuses_a_stack_that_is_not_a_gate_stack(tmp_path, capsys):
    code = main(["plan", "--stack-name", "honua-dogfood", "--seed", "1", "--minutes", "120", "--out", str(tmp_path)])
    assert code == 1 and "non-gate stack" in capsys.readouterr().err


def test_the_command_runs_nothing_without_execute(tmp_path):
    code = main(["run", "--stack-name", "honua-gate-1", "--seed", "1", "--minutes", "120", "--out", str(tmp_path),
                 "--bad-image-uri", "registry.example.invalid/honua@sha256:" + "b" * 64,
                 "--run-token", "1-1", "--harness", "harness", "--install-journal", "stacks.json"])
    assert code == 1 and (tmp_path / "soak-plan.json").exists()


def ledger_with(record_id: str = "a") -> WriteLedger:
    ledger = WriteLedger()
    ledger.sending(record_id, "v1")
    ledger.created(record_id, "1")
    return ledger


def test_an_unanswered_write_may_be_stored_or_not_but_only_once():
    ledger = ledger_with()
    ledger.sending("b", "v1")
    assert not ledger.verify([("a", "v1")]).problems
    assert not ledger.verify([("a", "v1"), ("b", "v1")]).problems
    assert ledger.verify([("a", "v1"), ("b", "v1"), ("b", "v1")]).duplicated == ("b",)


def test_an_acknowledged_edit_must_be_the_stored_value():
    ledger = ledger_with()
    ledger.editing("a", "v2")
    assert not ledger.verify([("a", "v1")]).problems and not ledger.editable()
    ledger.edited("a", "v2")
    assert ledger.verify([("a", "v1")]).altered == ("a",)


def test_a_ledger_without_an_acknowledged_write_proves_nothing():
    assert WriteLedger().verify([]).problems
