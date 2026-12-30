"""Unit tests for live failure-suite run history persistence and GitHub transport."""
from __future__ import annotations

import io
import json
import os
import sys
from urllib.parse import parse_qs, urlsplit
import zipfile

import pytest

import live_failure_flake_budget as flake_budget
import live_failure_flake_history as flake_history
from test_live_failure_flake_budget import (
    SHA_V1,
    _artifact_meta,
    _case_row,
    _history,
    _load_default_config,
    _make_run,
    _suite_summary,
)


def _zip_bytes(files: dict[str, dict]) -> bytes:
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
            status_filter = parse_qs(urlsplit(ep).query).get("status")
            matched = [r for r in runs if not status_filter or r.get("status", "completed") in status_filter]
            return json.dumps({"workflow_runs": matched}).encode("utf-8")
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


def test_flake_history_preserves_untouched_cases_and_detects_data_loss():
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


def test_filter_escalations_for_summary_keeps_only_executed_cases():
    report = {
        "status": "FAIL",
        "escalations": [
            {"caseId": "database_failover", "action": "open_or_update_issue", "title": "Flake budget breach: database_failover", "reason": "r1"},
            {"caseId": "ecs_task_kill", "action": "open_or_update_issue", "title": "Flake budget breach: ecs_task_kill", "reason": "r2"},
        ],
    }
    summary = _suite_summary([_case_row("ecs_task_kill")])
    filtered = flake_history.filter_escalations_for_summary(report, summary)
    assert [item["caseId"] for item in filtered["escalations"]] == ["ecs_task_kill"]


def test_fetch_prior_history_prefers_most_recently_updated_rerun_over_higher_run_id():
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


@pytest.mark.parametrize("waiting_status", ["pending", "waiting", "queued"])
def test_fetch_prior_history_reads_attempt_one_while_rerun_is_waiting(waiting_status):
    h_99_1 = _history([{"caseId": "ecs_task_kill", "currentDefinitionSha256": SHA_V1, "runs": [_make_run(1, "pass", runId="99-1")]}])
    h_100_1 = _history([{
        "caseId": "ecs_task_kill",
        "currentDefinitionSha256": SHA_V1,
        "runs": [_make_run(1, "pass", runId="99-1"), _make_run(2, "fail", runId="100-1")],
    }])
    runs = [
        {"id": 102, "status": "queued", "updated_at": "2026-12-12T00:00:00Z"},
        {"id": 100, "status": waiting_status, "updated_at": "2026-12-11T00:00:00Z"},
        {"id": 99, "status": "completed", "updated_at": "2026-12-09T00:00:00Z"},
    ]
    arts = {
        "102": [],
        "100": [{**_artifact_meta(1001, "live-failure-flake-history-100-1"), "created_at": "2026-12-10T00:00:00Z"}],
        "99": [{**_artifact_meta(991, "live-failure-flake-history-99-1"), "created_at": "2026-12-09T00:00:00Z"}],
    }
    zips = {"1001": _zip_bytes({"run-history.json": h_100_1}), "991": _zip_bytes({"run-history.json": h_99_1})}
    fake_gh = _fake_history_gh(runs, arts, zips)
    found_by_101 = flake_history.fetch_prior_history(flake_history.HistoryQuery("honua-io/honua-release", "101", 1), fake_gh)
    assert found_by_101 == h_100_1

    h_101_1 = _history([{
        "caseId": "ecs_task_kill",
        "currentDefinitionSha256": SHA_V1,
        "runs": [*h_100_1["cases"][0]["runs"], _make_run(3, "pass", runId="101-1")],
    }])
    runs_after_101 = [{"id": 101, "status": "completed", "updated_at": "2026-12-13T00:00:00Z"}, *runs]
    arts_after_101 = {**arts, "101": [{**_artifact_meta(1011, "live-failure-flake-history-101-1"), "created_at": "2026-12-13T00:00:00Z"}]}
    zips_after_101 = {**zips, "1011": _zip_bytes({"run-history.json": h_101_1})}
    found_by_100_2 = flake_history.fetch_prior_history(
        flake_history.HistoryQuery("honua-io/honua-release", "100", 2),
        _fake_history_gh(runs_after_101, arts_after_101, zips_after_101),
    )
    assert found_by_100_2 == h_101_1


def test_run_gh_times_out_and_kills_stalled_process(tmp_path, monkeypatch):
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
    fake_gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    with pytest.raises(flake_budget.FlakeBudgetError, match="timed out"):
        flake_history._run_gh(["api", "repos/x/y"], timeout_seconds=0.15)


def test_escalate_breaches_searches_each_label_case_insensitively():
    report = {"escalations": [{
        "caseId": "ecs_task_kill",
        "action": "open_or_update_issue",
        "labels": ["flake-budget-breach", "area/ci"],
        "title": "Flake budget breach: ecs_task_kill",
        "reason": "flake rate exceeded",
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
    calls: list[list[str]] = []
    art = {"id": 500, "name": "live-failure-suite-100-1", "expired": False, "created_at": "2026-12-10T00:00:00Z"}
    if bad_size is not None:
        art["size_in_bytes"] = bad_size
    fake_gh = _fake_history_gh([{"id": 100, "updated_at": "2026-12-10T00:00:00Z"}], {"100": [art]}, calls=calls)
    with pytest.raises(flake_budget.FlakeBudgetError, match="size_in_bytes"):
        flake_history.fetch_prior_history(flake_history.HistoryQuery("honua-io/honua-release", "101", 1), fake_gh)
    assert not any(call[1].endswith("/zip") for call in calls)


def test_fetch_prior_history_prefers_small_dedicated_history_artifact_over_large_suite_artifact():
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
    fake_gh = _fake_history_gh(
        [{"id": 90, "updated_at": "2026-11-01T00:00:00Z"}],
        {"90": [{"id": 400, "name": "live-failure-flake-history-90-1", "expired": True, "size_in_bytes": 512}]},
    )
    assert flake_history.fetch_prior_history(flake_history.HistoryQuery("honua-io/honua-release", "101", 1), fake_gh) is None
    assert "starting fresh" in capsys.readouterr().err


def test_flake_history_drops_retired_cases_so_removed_breach_does_not_stick_red():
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
