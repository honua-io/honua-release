"""The release train must keep a blocked verdict when the job itself succeeded."""
import io
import json
import re
import sys
from typing import NamedTuple

import pytest

from train_report import (
    ReportIdentity,
    assemble,
    main,
    rehearsal_overall,
    status_from_signal,
    strict_overall,
    write_report,
)
import workflow_artifacts as artifacts
import workflow_expressions as expressions


@pytest.mark.parametrize("signal,status", [
    ("pass", "pass"),
    ("fail", "fail"),
    ("blocked", "blocked"),
    ("skipped", "skipped"),
    ("success", "pass"),
    ("failure", "fail"),
    ("cancelled", "blocked"),
    ("", "fail"),
    ("timed_out", "fail"),
])
def test_a_verdict_is_kept_and_a_job_result_is_not_one(signal, status):
    assert status_from_signal(signal) == status


def test_blocked_stays_blocked_when_a_successful_job_would_otherwise_read_as_pass():
    assert status_from_signal("blocked") == "blocked"
    assert status_from_signal("success") == "pass"
    assert status_from_signal("blocked") != status_from_signal("success")


def test_a_failure_outranks_blocked_and_a_real_cut_rejects_a_skip():
    assert rehearsal_overall(["pass", "blocked"]) == "blocked"
    assert strict_overall(["pass", "blocked"]) == "blocked"
    assert strict_overall(["fail", "blocked"]) == "fail"
    assert strict_overall(["pass", "skipped"]) == "fail"
    assert rehearsal_overall(["pass", "skipped"]) == "pass"


def test_assemble_records_the_raw_signal_and_the_folded_verdict(tmp_path):
    document = assemble(
        ["build-test|blocked", "manifest|success", "e2e|failure"],
        ReportIdentity("2026.1-rc.1", True, "2026-11-04T00:00:00Z", "https://example.test/run/1"),
        rehearsal_overall,
    )
    assert document["dry_run"] is True
    assert document["overallStatus"] == "fail"
    assert [(row["gate"], row["status"], row["why"]) for row in document["gates"]] == [
        ("build-test", "blocked", "job/gate signal: blocked"),
        ("manifest", "pass", "job/gate signal: success"),
        ("e2e", "fail", "job/gate signal: failure"),
    ]
    assert document["summary"] == {"pass": 1, "fail": 1, "blocked": 1, "skipped": 0}
    out = tmp_path / "out" / "gate-report.json"
    write_report(out, document)
    assert json.loads(out.read_text())["overallStatus"] == "fail"


class ReportCase(NamedTuple):
    dry_run: str
    rows: str
    overall: str
    statuses: tuple[str, ...]


REPORT_CASES = (
    ReportCase("true", "cloud|skipped\nbuild-test|blocked\n", "blocked", ("skipped", "blocked")),
    ReportCase("false", "cloud|skipped\nbuild-test|blocked\n", "blocked", ("skipped", "blocked")),
    ReportCase("true", "cloud|skipped\n", "pass", ("skipped",)),
    ReportCase("false", "cloud|skipped\n", "fail", ("skipped",)),
)


@pytest.mark.parametrize("case", REPORT_CASES)
def test_cli_a_real_cut_rejects_a_skip_and_a_rehearsal_does_not(tmp_path, monkeypatch, case):
    monkeypatch.setattr(sys, "stdin", io.StringIO(case.rows))
    out = tmp_path / "gate-report.json"
    assert main(["--label", "2026.1-rc.1", "--dry-run", case.dry_run,
                 "--generated-at", "2026-11-04T00:00:00Z",
                 "--run-url", "https://example.test/run/1", "--out", str(out)]) == 0
    document = json.loads(out.read_text())
    assert document["dry_run"] is (case.dry_run == "true")
    assert document["overallStatus"] == case.overall
    assert tuple(row["status"] for row in document["gates"]) == case.statuses


def _assemble_step() -> dict:
    steps = artifacts.load(artifacts.WORKFLOWS / "release-train.yml")["jobs"]["report"]["steps"]
    return next(step for step in steps if step.get("name") == "Assemble platform gate-report.json")


def _verdict_rows() -> dict[str, str]:
    """Each train row that reads one gate's published verdict, and the job it reads."""
    jobs = artifacts.load(artifacts.WORKFLOWS / "release-train.yml")["jobs"]
    rows = {}
    for key, signal in _assemble_step()["env"].items():
        read = set(re.findall(r"needs\.(\w+)\.", str(signal)))
        if key.startswith("S_") and len(read) == 1 and "outputs.overall_status" in signal:
            rows[key], = read
    published = {job for job, spec in jobs.items() if job.startswith("gate_") and _publishes_verdict(spec["uses"])}
    # The Launch Stack and Runs-Itself verdicts are read together by the cloud-parity and journey rows.
    assert set(rows.values()) == published - {"gate_cloud_parity", "gate_runs_itself"}
    return rows


def _publishes_verdict(uses: str) -> bool:
    workflow = artifacts.WORKFLOWS / uses.split("@")[0].rsplit("/", 1)[1]
    return "overall_status" in ((artifacts.triggers(artifacts.load(workflow))["workflow_call"] or {}).get("outputs") or {})


@pytest.mark.parametrize("key,job", sorted(_verdict_rows().items()))
@pytest.mark.parametrize("result,verdict,status", [
    ("success", "pass", "pass"),
    ("success", "blocked", "blocked"),
    ("success", "fail", "fail"),
    ("success", "", "fail"),
    ("failure", "pass", "fail"),
    ("failure", "", "fail"),
    ("cancelled", "pass", "blocked"),
    ("skipped", "", "skipped"),
])
def test_a_train_row_passes_only_on_a_successful_gate_that_said_pass(key, job, result, verdict, status):
    values = {f"needs.{job}.result": result, f"needs.{job}.outputs.overall_status": verdict}
    assert status_from_signal(expressions.evaluate(_assemble_step()["env"][key], values)) == status


def test_the_train_assembles_its_report_with_the_shared_tool():
    run = _assemble_step()["run"]
    assert "python tools/train_report.py" in run
    assert "jq -R" not in run
