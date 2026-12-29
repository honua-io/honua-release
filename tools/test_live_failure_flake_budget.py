"""Offline fail-closed unit tests for the live failure-suite flake budget evaluator."""
from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path

import pytest

import live_failure_flake_budget as flake_budget

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "contracts" / "live-failure-flake-budget.json"
SHA_V1 = "a" * 64
SHA_V2 = "b" * 64


def _load_default_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _make_run(index: int, verdict: str = "pass", **overrides) -> dict:
    recorded_at = (dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc) + dt.timedelta(hours=index))
    base = {
        "runId": f"run-{index}",
        "recordedAt": recorded_at.isoformat().replace("+00:00", "Z"),
        "verdict": verdict,
        "definitionSha256": SHA_V1,
        "recoverySeconds": 42.5,
        "dataLossDetected": False,
    }
    base.update(overrides)
    return base


def _history(cases: list[dict]) -> dict:
    return {"schema": flake_budget.HISTORY_SCHEMA, "cases": cases}


def test_committed_flake_budget_config_is_valid():
    config = flake_budget.load_config(_load_default_config())
    assert config.entry_consecutive_greens == 3
    assert config.require_recovery_metric is True
    assert config.require_data_loss_check is True
    assert 0.0 < config.max_flake_rate < 1.0


def test_two_of_three_greens_rejected_from_gating():
    history = _history([{
        "caseId": "db-restart",
        "currentDefinitionSha256": SHA_V1,
        "admittedGating": False,
        "runs": [_make_run(1, "fail"), _make_run(2, "pass"), _make_run(3, "pass")],
    }])
    report = flake_budget.evaluate_history(_load_default_config(), history)
    assert report["status"] == "PASS"
    assert report["gatingCases"] == []
    assert len(report["soakEntryCases"]) == 1
    assert report["soakEntryCases"][0]["consecutiveGreens"] == 2
    assert report["budgetBreachingCases"] == []
    summary = flake_budget.render_summary(report)
    assert "Soak / Entry Cases (1)" in summary
    assert "db-restart" in summary


def test_three_consecutive_greens_with_metrics_admitted_to_gating():
    history = _history([{
        "caseId": "task-kill",
        "currentDefinitionSha256": SHA_V1,
        "admittedGating": False,
        "runs": [_make_run(1), _make_run(2), _make_run(3)],
    }])
    report = flake_budget.evaluate_history(_load_default_config(), history)
    assert report["status"] == "PASS"
    assert [c["caseId"] for c in report["gatingCases"]] == ["task-kill"]
    assert report["soakEntryCases"] == []
    assert report["budgetBreachingCases"] == []
    assert "Gating Cases (1)" in flake_budget.render_summary(report)


def test_three_greens_missing_recovery_or_data_loss_rejected_from_gating():
    missing_recovery = _make_run(3)
    del missing_recovery["recoverySeconds"]
    missing_data_loss = _make_run(3)
    del missing_data_loss["dataLossDetected"]
    history = _history([
        {
            "caseId": "no-recovery",
            "currentDefinitionSha256": SHA_V1,
            "runs": [_make_run(1), _make_run(2), missing_recovery],
        },
        {
            "caseId": "no-data-loss",
            "currentDefinitionSha256": SHA_V1,
            "runs": [_make_run(1), _make_run(2), missing_data_loss],
        },
        {
            "caseId": "with-data-loss",
            "currentDefinitionSha256": SHA_V1,
            "runs": [_make_run(1), _make_run(2), _make_run(3, dataLossDetected=True)],
        },
    ])
    report = flake_budget.evaluate_history(_load_default_config(), history)
    assert report["status"] == "FAIL"
    assert report["gatingCases"] == []
    soak_by_id = {case["caseId"]: case for case in report["soakEntryCases"]}
    breach_by_id = {case["caseId"]: case for case in report["budgetBreachingCases"]}
    assert set(soak_by_id) == {"no-recovery", "no-data-loss"}
    assert "missing recovery-time metric" in soak_by_id["no-recovery"]["reason"]
    assert "missing data-loss check" in soak_by_id["no-data-loss"]["reason"]
    assert set(breach_by_id) == {"with-data-loss"}
    assert "data loss" in breach_by_id["with-data-loss"]["reason"]


def test_flake_budget_breach_escalates_non_silently_and_exits_nonzero(tmp_path):
    history = _history([{
        "caseId": "alb-drain",
        "currentDefinitionSha256": SHA_V1,
        "admittedGating": True,
        "runs": [
            _make_run(1, "pass"),
            _make_run(2, "fail"),
            _make_run(3, "pass"),
            _make_run(4, "pass"),
            _make_run(5, "pass"),
        ],
    }])
    history_path = tmp_path / "history.json"
    report_path = tmp_path / "report.json"
    summary_path = tmp_path / "summary.md"
    history_path.write_text(json.dumps(history), encoding="utf-8")
    rc = flake_budget.main([
        "--config", str(CONFIG_PATH),
        "--history", str(history_path),
        "--report-out", str(report_path),
        "--summary-out", str(summary_path),
    ])
    assert rc == 1
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "FAIL"
    assert [c["caseId"] for c in report["budgetBreachingCases"]] == ["alb-drain"]
    assert len(report["escalations"]) == 1
    assert "flake-budget-breach" in report["escalations"][0]["labels"]
    assert report["escalations"][0]["action"] == "open_or_update_issue"
    assert "Budget-Breaching Cases (1)" in summary_path.read_text(encoding="utf-8")


def test_skipped_run_on_gating_case_breaches_instead_of_passing():
    history = _history([{
        "caseId": "worker-crash",
        "currentDefinitionSha256": SHA_V1,
        "admittedGating": True,
        "runs": [_make_run(1), _make_run(2), _make_run(3, "skipped")],
    }])
    report = flake_budget.evaluate_history(_load_default_config(), history)
    assert report["status"] == "FAIL"
    assert [c["caseId"] for c in report["budgetBreachingCases"]] == ["worker-crash"]


def test_modified_definition_resets_entry_streak():
    history = _history([{
        "caseId": "config-rollback",
        "currentDefinitionSha256": SHA_V2,
        "admittedGating": True,
        "runs": [
            _make_run(1, definitionSha256=SHA_V1),
            _make_run(2, definitionSha256=SHA_V1),
            _make_run(3, definitionSha256=SHA_V2),
            _make_run(4, definitionSha256=SHA_V2),
        ],
    }])
    report = flake_budget.evaluate_history(_load_default_config(), history)
    assert report["status"] == "PASS"
    assert report["gatingCases"] == []
    assert report["soakEntryCases"][0]["consecutiveGreens"] == 2
    assert "definition changed" in report["soakEntryCases"][0]["reason"]


def test_summary_distinguishes_all_three_buckets():
    history = _history([
        {
            "caseId": "healthy-gating",
            "currentDefinitionSha256": SHA_V1,
            "admittedGating": True,
            "runs": [_make_run(i) for i in range(1, 6)],
        },
        {
            "caseId": "warming-up",
            "currentDefinitionSha256": SHA_V1,
            "admittedGating": False,
            "runs": [_make_run(1), _make_run(2)],
        },
        {
            "caseId": "flaky-case",
            "currentDefinitionSha256": SHA_V1,
            "admittedGating": False,
            "runs": [_make_run(1), _make_run(2, "error"), _make_run(3), _make_run(4), _make_run(5)],
        },
    ])
    report = flake_budget.evaluate_history(_load_default_config(), history)
    assert report["status"] == "FAIL"
    assert [c["caseId"] for c in report["gatingCases"]] == ["healthy-gating"]
    assert [c["caseId"] for c in report["soakEntryCases"]] == ["warming-up"]
    assert [c["caseId"] for c in report["budgetBreachingCases"]] == ["flaky-case"]
    summary = flake_budget.render_summary(report)
    assert "Gating Cases (1)" in summary
    assert "Soak / Entry Cases (1)" in summary
    assert "Budget-Breaching Cases (1)" in summary


@pytest.mark.parametrize(("mutate", "match"), [
    (lambda h: h.update(cases=[]), "nonempty list"),
    (lambda h: h.update(schema="wrong"), "history.schema"),
    (lambda h: h["cases"][0]["runs"].clear(), "nonempty list"),
    (lambda h: h["cases"][0]["runs"][0].update(verdict="crashed"), "unknown verdict"),
    (lambda h: h["cases"][0]["runs"][0].update(recoverySeconds=-1), "nonnegative"),
    (lambda h: h["cases"][0]["runs"][0].update(recoverySeconds=True), "nonnegative"),
    (lambda h: h["cases"][0]["runs"][0].update(dataLossDetected="no"), "expected boolean"),
])
def test_invalid_history_fails_closed(mutate, match):
    history = _history([{
        "caseId": "case-a",
        "currentDefinitionSha256": SHA_V1,
        "runs": [_make_run(1)],
    }])
    mutate(history)
    with pytest.raises(flake_budget.FlakeBudgetError, match=match):
        flake_budget.evaluate_history(_load_default_config(), history)


def test_invalid_config_fails_closed():
    bad = copy.deepcopy(_load_default_config())
    bad["minRunsForBudget"] = 99
    with pytest.raises(flake_budget.FlakeBudgetError, match="must not exceed"):
        flake_budget.load_config(bad)


def test_cli_fails_closed_on_missing_input(tmp_path):
    rc = flake_budget.main([
        "--config", str(CONFIG_PATH),
        "--history", str(tmp_path / "does-not-exist.json"),
    ])
    assert rc == 1


def test_exact_five_percent_flake_boundary_does_not_breach():
    runs = [_make_run(1, "fail")] + [_make_run(i, "pass") for i in range(2, 21)]
    history = _history([{
        "caseId": "boundary-case",
        "currentDefinitionSha256": SHA_V1,
        "admittedGating": True,
        "runs": runs,
    }])
    report = flake_budget.evaluate_history(_load_default_config(), history)
    assert report["status"] == "PASS"
    assert report["budgetBreachingCases"] == []
    assert [c["caseId"] for c in report["gatingCases"]] == ["boundary-case"]
    assert report["gatingCases"][0]["flakeRate"] == 0.05


@pytest.mark.parametrize("pass_count", [3, 19])
def test_failure_after_entry_streak_breaches_even_without_admitted_gating_flag(pass_count):
    runs = [_make_run(i, "pass") for i in range(1, pass_count + 1)] + [_make_run(pass_count + 1, "fail")]
    history = _history([{
        "caseId": "implicit-admission",
        "currentDefinitionSha256": SHA_V1,
        "runs": runs,
    }])
    report = flake_budget.evaluate_history(_load_default_config(), history)
    assert report["status"] == "FAIL"
    assert [c["caseId"] for c in report["budgetBreachingCases"]] == ["implicit-admission"]
    assert report["soakEntryCases"] == []


@pytest.mark.parametrize("trailing_passes", [3, 19])
def test_data_loss_in_window_breaches_even_after_clean_recovery_runs(trailing_passes):
    runs = [_make_run(1, "fail", dataLossDetected=True)] + [
        _make_run(i, "pass") for i in range(2, trailing_passes + 2)
    ]
    history = _history([{
        "caseId": "data-loss-case",
        "currentDefinitionSha256": SHA_V1,
        "admittedGating": True,
        "runs": runs,
    }])
    report = flake_budget.evaluate_history(_load_default_config(), history)
    assert report["status"] == "FAIL"
    assert [c["caseId"] for c in report["budgetBreachingCases"]] == ["data-loss-case"]
    assert "data loss" in report["budgetBreachingCases"][0]["reason"]
    assert len(report["escalations"]) == 1
