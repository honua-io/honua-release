"""The AI compliance pack of an rc is proven by the release promise v2 report that admitted it."""
from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path

import pytest
import yaml

import ai_compliance_admission as admission
import ai_compliance_gate as gate
import release_promise_v2 as promise
import round_receipts as rounds
from test_ai_compliance_gate import _passing_source_map
from test_release_promise_v2 import ADMISSION, CANDIDATE, CONTRACT, NOW, SERVER_DIGEST, history, receipt, run

RC_CANDIDATE = gate.w.Candidate(CANDIDATE.server_sha, SERVER_DIGEST, CANDIDATE.id)
INPUTS = gate.GateInputs(RC_CANDIDATE, "rc", "2026.1-rc.3", NOW)
WHITE_HAT_CONTROL = "HONUA-AI-014"


def _record(row: dict) -> dict:
    if row["id"] == promise.SECURITY_SUMMARY_ROW:
        return {promise.MANIFEST_INPUT: {"actor": "mikemcdougall", "receipt": receipt(row["id"])}}
    return {workflow: history(row["id"], [run(row["id"], workflow, run_id, head_sha=CANDIDATE.server_sha)])
            for run_id, workflow in enumerate(row["producer"]["workflows"], start=1)}


def _admitted_report() -> dict:
    contract = copy.deepcopy(CONTRACT)
    for row in contract["rows"]:
        row["producer"]["state"] = "built"
    report = promise.evaluate(contract, {row["id"]: _record(row) for row in contract["rows"]}, ADMISSION)
    assert report["admissible"], report["red"]
    return {**report, "candidate": {"server_sha": CANDIDATE.server_sha, "server_digest": SERVER_DIGEST,
                                    "platform_lock": CANDIDATE.id}}


def _row(report: dict, row_id: str) -> dict:
    return next(row for row in report["rows"] if row["id"] == row_id)


def _matrix() -> dict:
    return json.loads(gate.DEFAULT_MATRIX.read_text(encoding="utf-8"))


def _drifted(report: dict) -> dict[str, list[str]]:
    matrix = _matrix()
    files = _passing_source_map(matrix)
    evidence = admission.AdmittedRows(report, RC_CANDIDATE, NOW)
    pack, _ = gate.evaluate_matrix(matrix, (evidence, INPUTS), gate.SourceReader(lambda repo, path: files.get((repo, path))))
    return {control["controlId"]: control["failures"] for control in pack["controls"] if control["failures"]}


def test_only_the_control_without_a_v2_row_fails_on_an_admitted_candidate():
    assert _drifted(_admitted_report()) == {WHITE_HAT_CONTROL: ["release promise v2 has no row for security-whitehat"]}


@pytest.mark.parametrize(("row_id", "controls"), [
    ("agent-default-deny", {"HONUA-AI-001", "HONUA-AI-002", "HONUA-AI-004", "HONUA-AI-005"}),
    ("install", {"HONUA-AI-003"}),
    ("supply", {"HONUA-AI-006"}),
    ("runs-itself", {"HONUA-AI-007"}),
    ("aot-soak", {"HONUA-AI-007"}),
    ("security-open-high", set()),
])
@pytest.mark.parametrize("status", ["WAIVED", "FAIL"])
def test_a_row_that_did_not_pass_fails_every_control_it_proves(row_id, controls, status):
    report = _admitted_report()
    _row(report, row_id)["status"] = status
    drifted = _drifted(report)
    assert set(drifted) == controls | {WHITE_HAT_CONTROL}
    assert all(any(f"promise row {row_id} status={status}" in failure for failure in drifted[control])
               for control in controls or {WHITE_HAT_CONTROL})


@pytest.mark.parametrize("observed_at", ["2026-12-08T11:59:59Z", "2026-12-10T12:00:01Z", "yesterday", None])
def test_a_receipt_older_than_its_row_allows_is_not_evidence(observed_at):
    report = _admitted_report()
    _row(report, "supply")["receipts"][1]["observedAt"] = observed_at
    assert _drifted(report)["HONUA-AI-006"] == ["promise row supply has no receipt of an age that the row allows"]


def test_a_receipt_bound_to_the_image_does_not_expire():
    report = _admitted_report()
    _row(report, "aot-soak")["receipts"][0]["observedAt"] = "2026-06-01T10:00:00Z"
    assert set(_drifted(report)) == {WHITE_HAT_CONTROL}


def test_a_passing_row_that_names_no_receipt_is_not_evidence():
    report = _admitted_report()
    _row(report, "aot-soak")["receipts"] = []
    assert _drifted(report)["HONUA-AI-007"] == ["promise row aot-soak has no receipt of an age that the row allows"]


@pytest.mark.parametrize("assertions", [{"live": True, "neverMeasured": True}, {"proposalOnly": 1}, {"proposalOnly": False}])
def test_an_assertion_the_v2_row_does_not_prove_fails_the_control(assertions):
    evidence = admission.AdmittedRows(_admitted_report(), RC_CANDIDATE, NOW)
    failures, bound = evidence({"promiseRows": ["security-agent-default-deny"], "requiredAssertions": assertions})
    assert failures == ["promise row agent-default-deny does not prove required assertions"] and bound == []


def test_every_receipt_behind_a_row_is_bound_by_hash():
    evidence = admission.AdmittedRows(_admitted_report(), RC_CANDIDATE, NOW)
    failures, bound = evidence({"promiseRows": ["supply-sbom", "supply-scan"]})
    digest = f"sha256:{promise._receipt_sha256(receipt('supply'))}"
    assert failures == [] and [(entry["workflow"], entry["runId"], entry["receiptSha256"]) for entry in bound] == [
        ("gate-sbom.yml", 1, digest), ("gate-security.yml", 2, digest)]


@pytest.mark.parametrize("change", [
    {"admissible": False}, {"admissible": "true"}, {"schema": "honua.release-promise-report/v1"},
    {"candidateId": "sha256:" + "0" * 64}, {"candidate": None}, {"rows": None}, {"rows": []},
    {"candidate": {"server_sha": "0" * 40, "server_digest": SERVER_DIGEST, "platform_lock": CANDIDATE.id}},
])
def test_a_report_that_does_not_admit_this_candidate_is_refused(change):
    with pytest.raises(ValueError, match="release promise v2 report"):
        admission.AdmittedRows({**_admitted_report(), **change}, RC_CANDIDATE, NOW)


def test_the_v2_rows_check_what_the_v1_assertions_named():
    assert {proof.row for proof in admission.ADMISSION_ROWS.values()} <= set(promise.ROW_IDS)
    assert "hardened-profile" in rounds.INSTALL_CHECKS and "operates-11" in rounds.RUNS_ITSELF_ROWS
    assert _row({"rows": CONTRACT["rows"]}, "supply")["producer"]["workflows"] == ["gate-sbom.yml", "gate-security.yml"]


def _fresh_report(path: Path) -> Path:
    report = _admitted_report()
    observed_at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for row in report["rows"]:
        for stamped in (row, *row.get("receipts", [])):
            stamped["observedAt"] = observed_at
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def test_the_command_reads_no_v1_contract_or_run_when_given_an_admission_report(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    source = tmp_path / "source"
    for (_, name), text in _passing_source_map(_matrix()).items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(text, encoding="utf-8")
    code = gate.main(["--server-sha", CANDIDATE.server_sha, "--server-digest", SERVER_DIGEST,
                      "--platform-lock", CANDIDATE.id, "--admission-report", str(_fresh_report(tmp_path / "report.json")),
                      "--contract", str(tmp_path / "absent.json"), "--source-root", str(source),
                      "--out-dir", str(tmp_path / "out")])
    errors = [line for line in capsys.readouterr().err.splitlines() if line.startswith("::error::")]
    assert code == 1 and len(errors) == 1 and WHITE_HAT_CONTROL in errors[0]
    pack = json.loads((tmp_path / "out/ai-guardrails-evidence-pack.json").read_text(encoding="utf-8"))
    assert {entry["row"] for entry in pack["boundReceipts"]} == {proof.row for proof in admission.ADMISSION_ROWS.values()}


def test_rc_release_proves_the_pack_from_its_own_enforced_report():
    workflow = yaml.safe_load((gate.ROOT / ".github/workflows/rc-release.yml").read_text(encoding="utf-8"))
    runs = [step.get("run", "") for step in workflow["jobs"]["gate-window"]["steps"]]
    evaluated = next(index for index, text in enumerate(runs) if "tools/rc_gate_window.py" in text)
    compiled = next(index for index, text in enumerate(runs) if "tools/ai_compliance_gate.py" in text)
    assert "--out gate-window.json" in runs[evaluated] and "--enforce" in runs[evaluated]
    assert evaluated < compiled and "--admission-report gate-window.json" in runs[compiled]
