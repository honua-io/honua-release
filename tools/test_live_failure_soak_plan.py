"""The soak's plan is drawn from its seed alone, and its ledger tells a lost write from one nobody was promised."""

from __future__ import annotations

import pytest

from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak.command import main
from tools.live_failure_suite.soak.ledger import WriteLedger
from tools.live_failure_suite.soak.plan import SoakRequest, draw_plan

HA, STANDARD = StackVariant.HIGH_AVAILABILITY, StackVariant.STANDARD
SEEDS = range(200)
RECORDED_SEED_ONE = ["ecs_task_kill", "bake_time_synthetic_probe", "database_stopped", "bad_image_deploy"]


def plan_of(seed: int, variant: StackVariant = HA, minutes: float = 170):
    return draw_plan(SoakRequest(seed, minutes, variant))


def test_a_seed_draws_the_same_soak_every_time():
    assert plan_of(7).to_dict() == plan_of(7).to_dict()
    assert len({str(plan_of(seed).to_dict()["injections"]) for seed in SEEDS}) > len(SEEDS) / 2


def test_the_drawn_order_of_a_seed_never_changes():
    """A recorded seed must replay after an upgrade of Python too."""
    assert [item.fault.fault_id for item in plan_of(1).injections] == RECORDED_SEED_ONE


@pytest.mark.parametrize("variant", [HA, STANDARD])
def test_every_soak_fits_its_time_and_ends_with_overlapping_faults(variant):
    for seed in SEEDS:
        plan = plan_of(seed, variant)
        assert sum(item.fault.seconds + item.pause_seconds for item in plan.injections) <= 170 * 60
        flags = [item.overlapping for item in plan.injections]
        assert flags == sorted(flags) and all(item.fault.fits(variant) for item in plan.injections)


def test_the_database_is_stopped_at_most_once_a_soak():
    drawn = [[item.fault.fault_id for item in plan_of(seed).injections].count("database_stopped") for seed in SEEDS]
    assert set(drawn) == {0, 1}


def test_a_soak_too_short_for_one_fault_is_refused():
    with pytest.raises(ValueError, match="too short"):
        plan_of(1, minutes=5)


def test_the_command_refuses_a_stack_that_is_not_a_gate_stack(tmp_path, capsys):
    code = main(["plan", "--stack-name", "honua-dogfood", "--seed", "1", "--minutes", "60", "--out", str(tmp_path)])
    assert code == 1 and "non-gate stack" in capsys.readouterr().err


def test_the_command_runs_nothing_without_execute(tmp_path):
    code = main(["run", "--stack-name", "honua-gate-1", "--seed", "1", "--minutes", "60", "--out", str(tmp_path),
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
