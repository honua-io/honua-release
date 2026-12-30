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


def _suite_summary(case_rows: list[dict], overall: str = "pass") -> dict:
    return {
        "schema": "honua.live-failure-suite/v1",
        "overall": overall,
        "exitCode": 0 if overall == "pass" else 1,
        "plannedCount": len(case_rows),
        "executedCount": sum(1 for row in case_rows if row.get("executed", True)),
        "counts": {
            "pass": sum(1 for row in case_rows if row["status"] == "pass"),
            "expected_fail": 0,
            "unexpected_fail": sum(1 for row in case_rows if row["status"] == "unexpected_fail"),
            "unexpected_pass": 0,
            "skipped": sum(1 for row in case_rows if row["status"] == "skipped"),
            "missing_assertion": 0,
            "inconclusive": 0,
            "rig_fault": sum(1 for row in case_rows if row["status"] == "rig_fault"),
        },
        "reasons": [],
        "cases": case_rows,
    }


def _case_row(case_id: str, **overrides) -> dict:
    status = overrides.get("status", "pass")
    probe_passed = overrides.get("probe_passed", True)
    probe_detail = overrides.get("probe_detail", "every acknowledged write read back")
    assertions = []
    if probe_passed is not None:
        assertions.append({
            "name": "data_integrity_probe",
            "executed": True,
            "passed": probe_passed,
            "detail": probe_detail,
            "measured": "probe-1",
        })
    return {
        "caseId": case_id,
        "kind": "failure",
        "expectation": "pass",
        "status": status,
        "recoverySeconds": overrides.get("recovery", 35.0),
        "recoveryLimit": {"seconds": 180.0, "provisional": False},
        "recoveryClock": {},
        "missingAssertions": [],
        "assertions": assertions,
        "error": "",
        "expectationNote": "",
        "notes": {},
        "executed": status != "skipped",
        "rigFaults": [],
        "opsInboxEntries": [],
        "phases": [],
    }


def _install_gh_stub(bin_dir: Path, state: dict, calls_log: Path) -> None:
    import sys
    bin_dir.mkdir(parents=True, exist_ok=True)
    state_file = bin_dir / "gh_state.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import io, json, sys, zipfile\n"
        f"state = json.loads(open({str(state_file)!r}, encoding='utf-8').read())\n"
        f"open({str(calls_log)!r}, 'a', encoding='utf-8').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['api']:\n"
        "    if state.get('fail_api'): raise SystemExit(1)\n"
        "    ep = args[1]\n"
        "    if '/workflows/' in ep: print(json.dumps({'workflow_runs': state.get('runs', [])}))\n"
        "    elif ep.endswith('/zip'):\n"
        "        art_id = ep.split('/artifacts/')[1].split('/')[0]\n"
        "        files = state.get('zip_files_by_artifact', {}).get(art_id, state.get('zip_files', {}))\n"
        "        buf = io.BytesIO()\n"
        "        with zipfile.ZipFile(buf, 'w') as zf:\n"
        "            for k, v in files.items(): zf.writestr(k, json.dumps(v))\n"
        "        sys.stdout.buffer.write(buf.getvalue())\n"
        "    elif '/artifacts' in ep:\n"
        "        run_id = ep.split('/runs/')[1].split('/')[0]\n"
        "        arts = state.get('artifacts_by_run', {}).get(run_id, state.get('artifacts', []))\n"
        "        print(json.dumps({'artifacts': arts}))\n"
        "    else: print('{}')\n"
        "elif args[:2] == ['issue', 'list']: print(json.dumps(state.get('open_issues', [])))\n"
        "elif args[:2] == ['label', 'list']: print(json.dumps([{'name': n} for n in state.get('labels', [])]))\n"
        "elif args[:2] in (['issue', 'create'], ['issue', 'comment'], ['label', 'create']): print('ok')\n"
        "else: raise SystemExit(1)\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)


def _workflow_steps() -> tuple[dict, dict]:
    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/live-failure-suite.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["live-failure-suite"]["steps"]
    flake_step = next(step for step in steps if "tools/live_failure_flake_budget.py" in str(step.get("run", "")))
    verdict_step = next(step for step in steps if step.get("name") == "Enforce fail-closed suite verdict")
    return flake_step, verdict_step


def _run_workflow_step(step: dict, run_root: Path, gh_state: dict) -> tuple[int, Path, Path]:
    import os
    import subprocess
    import sys

    bin_dir = run_root / "bin"
    calls_log = run_root / "calls.jsonl"
    _install_gh_stub(bin_dir, gh_state, calls_log)
    summary_md = run_root / "step-summary.md"
    env = {
        **os.environ,
        "RUNNER_TEMP": str(run_root),
        "GITHUB_RUN_ID": str(gh_state.get("current_run_id", "101")),
        "GITHUB_RUN_ATTEMPT": str(gh_state.get("current_attempt", "1")),
        "GITHUB_REPOSITORY": "honua-io/honua-release",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_STEP_SUMMARY": str(summary_md),
        "GH_TOKEN": "test-token",
        "PATH": f"{bin_dir}:{Path(sys.executable).parent}:{os.environ['PATH']}",
    }
    res = subprocess.run(["bash", "-euo", "pipefail", "-c", step["run"]], cwd=ROOT, env=env, capture_output=True, text=True)
    return res.returncode, summary_md, calls_log


def test_live_failure_workflow_wires_run_history_and_flake_budget():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/live-failure-suite.yml").read_text(encoding="utf-8"))
    assert workflow["permissions"]["actions"] == "read"
    assert workflow["permissions"]["issues"] == "write"
    steps = workflow["jobs"]["live-failure-suite"]["steps"]
    names = [step.get("name", "") for step in steps]
    flake_idx = next(i for i, step in enumerate(steps) if "tools/live_failure_flake_budget.py" in str(step.get("run", "")))
    history_upload_idx = next(
        i for i, step in enumerate(steps)
        if "upload-artifact" in str(step.get("uses", ""))
        and "live-failure-flake-history-" in str((step.get("with") or {}).get("name", ""))
    )
    upload_idx = next(
        i for i, step in enumerate(steps)
        if "upload-artifact" in str(step.get("uses", ""))
        and "live-failure-suite-" in str((step.get("with") or {}).get("name", ""))
    )
    verdict_idx = names.index("Enforce fail-closed suite verdict")
    assert flake_idx < history_upload_idx < upload_idx < verdict_idx
    assert steps[history_upload_idx]["with"]["retention-days"] == 90
    flake_step = steps[flake_idx]
    assert flake_step.get("timeout-minutes") == 5
    assert "always()" in str(flake_step.get("if", ""))
    assert "tools/live_failure_flake_history.py record" in flake_step["run"]
    assert "--current-run-id" in flake_step["run"]
    assert "--current-attempt" in flake_step["run"]
    assert "contracts/live-failure-flake-budget.json" in flake_step["run"]
    assert "tools/live_failure_flake_history.py escalate" in flake_step["run"]
    assert "flake-budget-report.json" in steps[verdict_idx]["run"]


def test_live_failure_workflow_flake_step_bootstraps_first_run(tmp_path):
    flake_step, verdict_step = _workflow_steps()
    suite_dir = tmp_path / "live-failure-suite"
    suite_dir.mkdir(parents=True)
    (suite_dir / "summary.json").write_text(json.dumps(_suite_summary([_case_row("ecs_task_kill")])), encoding="utf-8")
    rc, summary_md, _ = _run_workflow_step(flake_step, tmp_path, {"runs": []})
    assert rc == 0
    history = json.loads((suite_dir / "run-history.json").read_text(encoding="utf-8"))
    assert history["schema"] == flake_budget.HISTORY_SCHEMA
    assert len(history["cases"][0]["runs"]) == 1
    assert json.loads((suite_dir / "flake-budget-report.json").read_text(encoding="utf-8"))["status"] == "PASS"
    assert "Soak / Entry Cases (1)" in summary_md.read_text(encoding="utf-8")
    verdict_rc, _, _ = _run_workflow_step(verdict_step, tmp_path, {"runs": []})
    assert verdict_rc == 0


def _artifact_meta(artifact_id: int, name: str, size: int = 512) -> dict:
    return {"id": artifact_id, "name": name, "expired": False, "size_in_bytes": size, "created_at": "2026-12-10T00:00:00Z"}


def test_live_failure_workflow_flake_step_fails_and_escalates_on_breach(tmp_path):
    import live_failure_flake_history as flake_history

    flake_step, verdict_step = _workflow_steps()
    sha = flake_history.case_definition_sha256("ecs_task_kill")
    prior = _history([{
        "caseId": "ecs_task_kill",
        "currentDefinitionSha256": sha,
        "admittedGating": False,
        "runs": [_make_run(1, "pass", definitionSha256=sha), _make_run(2, "fail", definitionSha256=sha),
                 _make_run(3, "pass", definitionSha256=sha), _make_run(4, "pass", definitionSha256=sha)],
    }])
    suite_dir = tmp_path / "live-failure-suite"
    suite_dir.mkdir(parents=True)
    (suite_dir / "summary.json").write_text(json.dumps(_suite_summary([_case_row("ecs_task_kill")])), encoding="utf-8")
    gh_state = {
        "current_run_id": "102",
        "runs": [{"id": 100, "updated_at": "2026-12-10T00:00:00Z"}],
        "artifacts": [_artifact_meta(999, "live-failure-suite-100-1", 1024)],
        "zip_files": {"run-history.json": prior},
        "open_issues": [],
        "labels": ["area/ci", "rc.3"],
    }
    rc, summary_md, calls_log = _run_workflow_step(flake_step, tmp_path, gh_state)
    assert rc == 1
    report = json.loads((suite_dir / "flake-budget-report.json").read_text(encoding="utf-8"))
    assert report["status"] == "FAIL" and [c["caseId"] for c in report["budgetBreachingCases"]] == ["ecs_task_kill"]
    assert "Budget-Breaching Cases (1)" in summary_md.read_text(encoding="utf-8")
    gh_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert [c for c in gh_calls if c[:2] == ["label", "create"]] == [
        ["label", "create", "flake-budget-breach", "--description", "Live failure suite flake budget escalation"]
    ]
    create_calls = [c for c in gh_calls if c[:2] == ["issue", "create"]]
    assert len(create_calls) == 1 and "Flake budget breach: ecs_task_kill" in create_calls[0]
    assert _run_workflow_step(verdict_step, tmp_path, gh_state)[0] == 1


def test_live_failure_workflow_flake_step_fails_closed_on_history_api_error(tmp_path):
    flake_step, _ = _workflow_steps()
    suite_dir = tmp_path / "live-failure-suite"
    suite_dir.mkdir(parents=True)
    (suite_dir / "summary.json").write_text(json.dumps(_suite_summary([_case_row("ecs_task_kill")])), encoding="utf-8")
    rc, _, _ = _run_workflow_step(flake_step, tmp_path, {"fail_api": True, "current_run_id": "103"})
    assert rc == 1
    assert not (suite_dir / "run-history.json").exists()


def test_flake_history_preserves_untouched_cases_and_detects_data_loss():
    import live_failure_flake_history as flake_history

    config = flake_budget.load_config(_load_default_config())
    sha_kill = flake_history.case_definition_sha256("ecs_task_kill")
    sha_failover = flake_history.case_definition_sha256("database_failover")
    prior = _history([{
        "caseId": "database_failover",
        "currentDefinitionSha256": sha_failover,
        "admittedGating": True,
        "admittedDefinitionSha256": sha_failover,
        "runs": [_make_run(1, "pass", definitionSha256=sha_failover)],
    }])
    summary = _suite_summary([
        _case_row("ecs_task_kill", status="unexpected_fail", probe_passed=False,
                  probe_detail="data loss probe checksum mismatch"),
    ], overall="fail")
    options = flake_history.RecordOptions(run_id="200-1", recorded_at="2026-12-20T00:00:00Z", config=config)
    updated = flake_history.append_run_history(prior, summary, options)
    by_id = {case["caseId"]: case for case in updated["cases"]}
    assert set(by_id) == {"database_failover", "ecs_task_kill"}
    assert by_id["database_failover"]["admittedGating"] is True
    assert by_id["ecs_task_kill"]["currentDefinitionSha256"] == sha_kill
    assert by_id["ecs_task_kill"]["runs"][-1]["dataLossDetected"] is True
    report = flake_budget.evaluate_history(_load_default_config(), updated)
    assert report["status"] == "FAIL"
    assert [c["caseId"] for c in report["budgetBreachingCases"]] == ["ecs_task_kill"]


def test_escalate_breaches_updates_existing_issue_without_creating_duplicate():
    import live_failure_flake_history as flake_history

    report = {
        "escalations": [{
            "caseId": "ecs_task_kill",
            "action": "open_or_update_issue",
            "labels": ["flake-budget-breach", "area/ci", "rc.3"],
            "title": "Flake budget breach: ecs_task_kill",
            "reason": "data loss detected within the rolling window",
        }]
    }
    calls: list[list[str]] = []

    def fake_gh(args: list[str]) -> bytes:
        calls.append(args)
        if args[:2] == ["issue", "list"]:
            return json.dumps([{"number": 77, "title": "Flake budget breach: ecs_task_kill"}]).encode("utf-8")
        return b""

    actions = flake_history.escalate_breaches(report, "https://github.com/honua-io/honua-release/actions/runs/200", fake_gh)
    assert actions == ["commented:#77"]
    assert any(call[:3] == ["issue", "comment", "77"] for call in calls)
    assert not any(call[:2] == ["issue", "create"] for call in calls)


def test_live_failure_workflow_rerun_attempt_preserves_attempt_one_failure(tmp_path):
    import live_failure_flake_history as flake_history

    flake_step, _ = _workflow_steps()
    sha = flake_history.case_definition_sha256("ecs_task_kill")
    run99_history = _history([{
        "caseId": "ecs_task_kill", "currentDefinitionSha256": sha, "admittedGating": False,
        "runs": [_make_run(1, "pass", runId="99-1", definitionSha256=sha)],
    }])
    suite_dir = tmp_path / "live-failure-suite"
    suite_dir.mkdir(parents=True)
    art99 = {**_artifact_meta(990, "live-failure-flake-history-99-1"), "created_at": "2026-12-09T00:00:00Z"}
    (suite_dir / "summary.json").write_text(
        json.dumps(_suite_summary([_case_row("ecs_task_kill", status="unexpected_fail")], overall="fail")), encoding="utf-8")
    rc1, _, _ = _run_workflow_step(flake_step, tmp_path, {
        "current_run_id": "100", "current_attempt": "1",
        "runs": [{"id": 99, "updated_at": "2026-12-09T00:00:00Z"}],
        "artifacts_by_run": {"99": [art99]},
        "zip_files_by_artifact": {"990": {"run-history.json": run99_history}},
    })
    assert rc1 == 0
    attempt1_history = json.loads((suite_dir / "run-history.json").read_text(encoding="utf-8"))
    assert [(r["runId"], r["verdict"]) for r in attempt1_history["cases"][0]["runs"]] == [("99-1", "pass"), ("100-1", "fail")]
    (suite_dir / "summary.json").write_text(
        json.dumps(_suite_summary([_case_row("ecs_task_kill", status="pass")], overall="pass")), encoding="utf-8")
    rc2, _, _ = _run_workflow_step(flake_step, tmp_path, {
        "current_run_id": "100", "current_attempt": "2",
        "runs": [{"id": 99, "updated_at": "2026-12-09T00:00:00Z"}],
        "artifacts_by_run": {"99": [art99], "100": [_artifact_meta(1001, "live-failure-flake-history-100-1", 640)]},
        "zip_files_by_artifact": {"990": {"run-history.json": run99_history}, "1001": {"run-history.json": attempt1_history}},
    })
    assert rc2 == 0
    attempt2_history = json.loads((suite_dir / "run-history.json").read_text(encoding="utf-8"))
    assert [(r["runId"], r["verdict"]) for r in attempt2_history["cases"][0]["runs"]] == [
        ("99-1", "pass"), ("100-1", "fail"), ("100-2", "pass"),
    ]


def _zip_bytes(files: dict[str, dict]) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, doc in files.items():
            zf.writestr(name, json.dumps(doc))
    return buf.getvalue()


def _fake_history_gh(runs: list[dict], arts_by_run: dict[str, list[dict]], zips: dict[str, bytes] | None = None,
                     calls: list[list[str]] | None = None):
    def fake_gh(args: list[str]) -> bytes:
        if calls is not None:
            calls.append(args)
        ep = args[1]
        if "/workflows/" in ep:
            return json.dumps({"workflow_runs": runs}).encode("utf-8")
        if "/artifacts/" in ep and ep.endswith("/zip"):
            art_id = ep.split("/artifacts/")[1].split("/")[0]
            if zips is None or art_id not in zips:
                raise AssertionError(f"unexpected /zip call: {args}")
            return zips[art_id]
        if "/runs/" in ep and "/artifacts" in ep:
            run_id = ep.split("/runs/")[1].split("/")[0]
            return json.dumps({"artifacts": arts_by_run[run_id]}).encode("utf-8")
        raise AssertionError(f"unexpected gh call: {args}")
    return fake_gh


def test_fetch_prior_history_prefers_most_recently_updated_rerun_over_higher_run_id():
    import live_failure_flake_history as flake_history

    h_old = _history([{"caseId": "ecs_task_kill", "currentDefinitionSha256": SHA_V1, "runs": [_make_run(1, runId="100-1")]}])
    h_rerun = _history([{"caseId": "ecs_task_kill", "currentDefinitionSha256": SHA_V1, "runs": [_make_run(2, runId="95-2")]}])
    fake_gh = _fake_history_gh(
        [{"id": 100, "updated_at": "2026-12-05T00:00:00Z"}, {"id": 95, "updated_at": "2026-12-10T00:00:00Z"}],
        {
            "95": [{**_artifact_meta(2002, "live-failure-flake-history-95-2"), "created_at": "2026-12-10T00:00:00Z"}],
            "100": [{**_artifact_meta(1001, "live-failure-flake-history-100-1"), "created_at": "2026-12-05T00:00:00Z"}],
        },
        {"2002": _zip_bytes({"run-history.json": h_rerun}), "1001": _zip_bytes({"run-history.json": h_old})},
    )
    assert flake_history.fetch_prior_history(flake_history.HistoryQuery("honua-io/honua-release", "101", 1), fake_gh) == h_rerun


@pytest.mark.parametrize("attempt2_has_suite_artifact", [True, False])
def test_fetch_prior_history_ignores_stale_attempt_from_empty_rerun(attempt2_has_suite_artifact):
    import live_failure_flake_history as flake_history

    h_95_1 = _history([{"caseId": "ecs_task_kill", "currentDefinitionSha256": SHA_V1, "runs": [_make_run(1, "pass", runId="95-1")]}])
    h_100_1 = _history([{"caseId": "ecs_task_kill", "currentDefinitionSha256": SHA_V1, "runs": [_make_run(2, "fail", runId="100-1")]}])
    arts_95 = [{**_artifact_meta(951, "live-failure-flake-history-95-1"), "created_at": "2026-12-01T00:00:00Z"}]
    if attempt2_has_suite_artifact:
        arts_95.append({**_artifact_meta(952, "live-failure-suite-95-2"), "created_at": "2026-12-10T00:00:00Z"})
    fake_gh = _fake_history_gh(
        [{"id": 95, "updated_at": "2026-12-10T00:00:00Z"}, {"id": 100, "updated_at": "2026-12-05T00:00:00Z"}],
        {"95": arts_95, "100": [{**_artifact_meta(1001, "live-failure-flake-history-100-1"), "created_at": "2026-12-05T00:00:00Z"}]},
        {
            "952": _zip_bytes({"summary.json": {"schema": "honua.live-failure-suite/v1"}}),
            "951": _zip_bytes({"run-history.json": h_95_1}),
            "1001": _zip_bytes({"run-history.json": h_100_1}),
        },
    )
    assert flake_history.fetch_prior_history(flake_history.HistoryQuery("honua-io/honua-release", "101", 1), fake_gh) == h_100_1


def test_run_gh_times_out_and_kills_stalled_process(tmp_path, monkeypatch):
    import os
    import sys
    import live_failure_flake_history as flake_history

    fake_gh = tmp_path / "gh"
    fake_gh.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
    fake_gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    with pytest.raises(flake_budget.FlakeBudgetError, match="timed out"):
        flake_history._run_gh(["api", "repos/x/y"], timeout_seconds=0.15)


def test_escalate_breaches_searches_each_label_case_insensitively():
    import live_failure_flake_history as flake_history

    report = {"escalations": [{
        "caseId": "ecs_task_kill", "action": "open_or_update_issue", "labels": ["flake-budget-breach", "area/ci"],
        "title": "Flake budget breach: ecs_task_kill", "reason": "flake rate exceeded",
    }]}
    calls: list[list[str]] = []

    def fake_gh(args: list[str]) -> bytes:
        calls.append(args)
        if args[:2] == ["issue", "list"]:
            return b"[]"
        if args[:2] == ["label", "list"]:
            assert "--search" in args
            return json.dumps([{"name": "Area/CI"}] if args[args.index("--search") + 1] == "area/ci" else []).encode("utf-8")
        return b""

    assert flake_history.escalate_breaches(report, "https://github.com/honua-io/honua-release/actions/runs/201", fake_gh) == [
        "created:Flake budget breach: ecs_task_kill"
    ]
    assert [c for c in calls if c[:2] == ["label", "create"]] == [
        ["label", "create", "flake-budget-breach", "--description", "Live failure suite flake budget escalation"]
    ]


@pytest.mark.parametrize("bad_size", [None, 0, -1, 25 * 1024 * 1024 + 1])
def test_fetch_prior_history_refuses_oversized_or_invalid_artifact_without_downloading(bad_size):
    import live_failure_flake_history as flake_history

    calls: list[list[str]] = []
    art = {"id": 500, "name": "live-failure-suite-100-1", "expired": False, "created_at": "2026-12-10T00:00:00Z"}
    if bad_size is not None:
        art["size_in_bytes"] = bad_size
    fake_gh = _fake_history_gh([{"id": 100, "updated_at": "2026-12-10T00:00:00Z"}], {"100": [art]}, calls=calls)
    with pytest.raises(flake_budget.FlakeBudgetError, match="size_in_bytes"):
        flake_history.fetch_prior_history(flake_history.HistoryQuery("honua-io/honua-release", "101", 1), fake_gh)
    assert not any(call[1].endswith("/zip") for call in calls)


def test_fetch_prior_history_prefers_small_dedicated_history_artifact_over_large_suite_artifact():
    import live_failure_flake_history as flake_history

    expected = _history([{"caseId": "ecs_task_kill", "currentDefinitionSha256": SHA_V1, "runs": [_make_run(1)]}])
    calls: list[list[str]] = []
    fake_gh = _fake_history_gh(
        [{"id": 100, "updated_at": "2026-12-10T00:00:00Z"}],
        {"100": [
            {**_artifact_meta(601, "live-failure-suite-100-1", 50 * 1024 * 1024), "created_at": "2026-12-10T00:00:01Z"},
            {**_artifact_meta(600, "live-failure-flake-history-100-1", 512), "created_at": "2026-12-10T00:00:00Z"},
        ]},
        {"600": _zip_bytes({"run-history.json": expected})},
        calls=calls,
    )
    assert flake_history.fetch_prior_history(flake_history.HistoryQuery("honua-io/honua-release", "101", 1), fake_gh) == expected
    assert any(call[1].endswith("/artifacts/600/zip") for call in calls)


def test_fetch_prior_history_warns_when_prior_runs_exist_without_usable_history(capsys):
    import live_failure_flake_history as flake_history

    fake_gh = _fake_history_gh(
        [{"id": 90, "updated_at": "2026-11-01T00:00:00Z"}],
        {"90": [{"id": 400, "name": "live-failure-flake-history-90-1", "expired": True, "size_in_bytes": 512}]},
    )
    assert flake_history.fetch_prior_history(flake_history.HistoryQuery("honua-io/honua-release", "101", 1), fake_gh) is None
    assert "starting fresh" in capsys.readouterr().err


def test_flake_history_drops_retired_cases_so_removed_breach_does_not_stick_red():
    import live_failure_flake_history as flake_history

    config = flake_budget.load_config(_load_default_config())
    prior = _history([
        {
            "caseId": "retired_removed_case",
            "currentDefinitionSha256": SHA_V1,
            "admittedGating": True,
            "runs": [_make_run(1, "fail", dataLossDetected=True)],
        },
        {
            "caseId": "database_failover",
            "currentDefinitionSha256": flake_history.case_definition_sha256("database_failover"),
            "admittedGating": True,
            "runs": [_make_run(1, "pass", definitionSha256=flake_history.case_definition_sha256("database_failover"))],
        },
    ])
    summary = _suite_summary([_case_row("ecs_task_kill")], overall="pass")
    options = flake_history.RecordOptions(run_id="201-1", recorded_at="2026-12-21T00:00:00Z", config=config)
    updated = flake_history.append_run_history(prior, summary, options)
    assert {case["caseId"] for case in updated["cases"]} == {"database_failover", "ecs_task_kill"}
    assert flake_budget.evaluate_history(_load_default_config(), updated)["status"] == "PASS"
