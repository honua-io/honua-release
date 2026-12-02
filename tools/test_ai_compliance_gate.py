"""Unit tests for the fail-closed AI Guardrails compliance matrix and evidence-pack compiler."""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
from pathlib import Path

import jsonschema
import pytest
import yaml

import ai_compliance_gate as gate
import ai_compliance_render as render
import rc_gate_window as w
import release_promise as rp

ROOT = Path(__file__).resolve().parents[1]
NOW = dt.datetime(2026, 12, 1, 16, 0, 0, tzinfo=dt.timezone.utc)
SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
LOCK = "sha256:" + "c" * 64
CANDIDATE = w.Candidate(SHA, DIGEST, LOCK)


def _load_matrix() -> dict:
    return json.loads(gate.DEFAULT_MATRIX.read_text(encoding="utf-8"))


def _load_schema() -> dict:
    return json.loads(gate.DEFAULT_SCHEMA.read_text(encoding="utf-8"))


def _passing_source_map(matrix: dict) -> dict[tuple[str, str], str]:
    files: dict[tuple[str, str], str] = {}
    for ctrl in matrix["controls"]:
        for inv in ctrl["evidenceRequirements"]["sourceInvariants"]:
            key = (inv["repo"], inv["path"])
            text = files.get(key, "// placeholder\n")
            if inv["rule"] == "must_contain":
                text += inv["pattern"] + "\n"
            files[key] = text
    return files


def _passing_records(contract_by_id: dict[str, dict], observed_at: str = "2026-12-01T12:00:00Z") -> dict[str, list[dict]]:
    records: dict[str, list[dict]] = {}
    for row_id, row in contract_by_id.items():
        if row.get("source") == "manifest-input":
            doc = {
                "schema": "honua.release-promise-receipt/v1",
                "row": row_id,
                "status": "PASS",
                "serverSha": SHA,
                "imageDigest": DIGEST,
                "platformLockDigest": LOCK,
                "observedAt": observed_at,
                "openHighFindings": 0,
                "assertions": dict(row["assertions"]),
            }
            records[row_id] = [{"source": "manifest-input", "actor": "mikemcdougall", "reports": [doc]}]
            continue
        doc = {
            "schema": "honua.release-promise-receipt/v1",
            "row": row_id,
            "status": "PASS",
            "serverSha": SHA,
            "imageDigest": DIGEST,
            "platformLockDigest": LOCK,
            "observedAt": observed_at,
            "sourceObservedAt": observed_at,
            "stackName": "honua-gate-test",
            "imageSizeBytes": 210_000_000,
            "assertions": dict(row["assertions"]),
        }
        if row_id == "security-whitehat":
            report_body = b"whitehat ok\n"
            report_sha = hashlib.sha256(report_body).hexdigest()
            doc["stackName"] = "honua-gate-whitehat"
            doc["stackId"] = "honua-gate-whitehat-stack-id"
            doc["openNewHighFindings"] = 0
            doc["openNewCriticalFindings"] = 0
            doc["reviews"] = [
                {"reviewer": "rev-a", "model": "claude-fable-5-2", "source": True, "live": True,
                 "status": "PASS", "report": "a.md", "reportSha256": report_sha},
                {"reviewer": "rev-b", "model": "gpt-6-astra", "source": True, "live": True,
                 "status": "PASS", "report": "b.md", "reportSha256": report_sha},
            ]
            doc["_archivedReports"] = ["a.md", "b.md"]
        if row_id == "aot-memory-soak":
            doc["durationSeconds"] = 600
            doc["swapDisabled"] = True
            doc["oomKillCount"] = 0
            doc["http5xxCount"] = 0
            doc["totalRequests"] = 2000
            doc["workloadsCovered"] = [
                "featureserver-pbf", "featureserver-json", "ogc-items", "mvt-tiles", "skia-export",
            ]
            doc["memoryLimitBytes"] = 536_870_912
            doc["warmupRssBytes"] = 100_000_000
            doc["peakRssBytes"] = 120_000_000
            doc["finalRssBytes"] = 110_000_000
            doc["p50LatencyMs"] = 5.0
            doc["p95LatencyMs"] = 15.0
            doc["p99LatencyMs"] = 30.0
        records[row_id] = [{
            "id": 9001,
            "status": "completed",
            "conclusion": "success",
            "head_branch": "trunk",
            "event": "workflow_dispatch",
            "path": f".github/workflows/{row['workflow']}",
            "run_started_at": observed_at,
            "updated_at": observed_at,
            "reports": [doc],
        }]
    return records


def test_committed_matrix_passes_schema_and_full_framework_coverage():
    matrix = _load_matrix()
    schema = _load_schema()
    gate.validate_matrix(matrix, schema)
    assert gate.main(["--check-matrix-only"]) == 0


def test_matrix_rejects_missing_mandatory_framework_id():
    matrix = _load_matrix()
    for ctrl in matrix["controls"]:
        asi = ctrl["mappings"].get("OWASP-ASI-2026")
        if asi and "ASI10" in asi:
            asi.remove("ASI10")
            if not asi:
                del ctrl["mappings"]["OWASP-ASI-2026"]
    with pytest.raises(ValueError, match="missing mandatory OWASP-ASI-2026 IDs: \\['ASI10'\\]"):
        gate.validate_matrix(matrix, _load_schema())


def test_matrix_rejects_unknown_status_tag():
    matrix = _load_matrix()
    matrix["controls"][0]["status"] = "PARTIALLY_PROVEN"
    with pytest.raises(jsonschema.ValidationError):
        gate.validate_matrix(matrix, _load_schema())


def test_matrix_rejects_public_claim_on_non_proven_control():
    matrix = _load_matrix()
    p0 = next(c for c in matrix["controls"] if c["status"] == "P0_PRE_GA")
    p0["publicClaimAllowed"] = True
    with pytest.raises(ValueError, match="cannot set publicClaimAllowed=true"):
        gate.validate_matrix(matrix, _load_schema())


def test_rc_profile_passes_and_renders_deterministic_pack_and_checklist(tmp_path):
    matrix = _load_matrix()
    contract_by_id = {r["id"]: r for r in rp.load_contract(gate.DEFAULT_CONTRACT)}
    records = _passing_records(contract_by_id)
    files = _passing_source_map(matrix)
    reader = gate.SourceReader(lambda repo, path: files.get((repo, path)))
    inputs = gate.GateInputs(CANDIDATE, "rc", "2026.1-rc.3", NOW)
    pack, errors = gate.evaluate_matrix(matrix, (contract_by_id, records, inputs), reader)
    assert errors == []
    assert pack["summary"]["verdict"] == "PASS"
    assert pack["summary"]["driftedControls"] == 0
    assert pack["summary"]["P0_PRE_GA"] > 0

    out_dir = tmp_path / "out"
    receipt_path = tmp_path / "receipts/security-ai-compliance.json"
    render.write_outputs(out_dir, pack, receipt_path)
    checklist = (out_dir / "AI-GUARDRAILS-COMPLIANCE-CHECKLIST.md").read_text(encoding="utf-8")
    assert "Non-Certification Notice" in checklist
    assert "cosign verify-blob ai-guardrails-evidence-pack.json" in checklist
    assert "cosign verify-blob AI-GUARDRAILS-COMPLIANCE-CHECKLIST.md" in checklist
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["row"] == "security-ai-compliance"
    assert receipt["status"] == "PASS"
    assert receipt["assertions"] == {"live": True, "driftedControls": 0, "zeroVaporware": True}


def test_drift_detected_when_source_invariant_fails():
    matrix = _load_matrix()
    contract_by_id = {r["id"]: r for r in rp.load_contract(gate.DEFAULT_CONTRACT)}
    records = _passing_records(contract_by_id)
    files = _passing_source_map(matrix)
    mcp_key = ("honua-io/honua-server", "src/Honua.Ai/Features/Protocols/Mcp/Mcp/McpDataAccessSurface.cs")
    files[mcp_key] = "public void honua_edit_features() {}"
    reader = gate.SourceReader(lambda repo, path: files.get((repo, path)))
    inputs = gate.GateInputs(CANDIDATE, "rc", "2026.1-rc.3", NOW)
    pack, errors = gate.evaluate_matrix(matrix, (contract_by_id, records, inputs), reader)
    assert pack["summary"]["verdict"] == "FAIL"
    assert pack["summary"]["driftedControls"] == 1
    assert any(err.startswith("DRIFT_DETECTED:HONUA-AI-001:") for err in errors)
    c001 = next(c for c in pack["controls"] if c["controlId"] == "HONUA-AI-001")
    assert c001["verifiedStatus"] == "DRIFT_DETECTED"
    assert c001["publicClaimAllowed"] is False


def test_drift_detected_when_receipt_is_stale():
    matrix = _load_matrix()
    contract_by_id = {r["id"]: r for r in rp.load_contract(gate.DEFAULT_CONTRACT)}
    records = _passing_records(contract_by_id, observed_at="2026-11-20T00:00:00Z")
    files = _passing_source_map(matrix)
    reader = gate.SourceReader(lambda repo, path: files.get((repo, path)))
    inputs = gate.GateInputs(CANDIDATE, "rc", "2026.1-rc.3", NOW)
    pack, errors = gate.evaluate_matrix(matrix, (contract_by_id, records, inputs), reader)
    assert pack["summary"]["verdict"] == "FAIL"
    assert pack["summary"]["driftedControls"] > 0
    assert any(err.startswith("DRIFT_DETECTED:") for err in errors)


def test_ga_profile_blocks_unresolved_p0_controls():
    matrix = _load_matrix()
    contract_by_id = {r["id"]: r for r in rp.load_contract(gate.DEFAULT_CONTRACT)}
    records = _passing_records(contract_by_id)
    files = _passing_source_map(matrix)
    reader = gate.SourceReader(lambda repo, path: files.get((repo, path)))
    inputs = gate.GateInputs(CANDIDATE, "ga", "2026.1", NOW)
    pack, errors = gate.evaluate_matrix(matrix, (contract_by_id, records, inputs), reader)
    assert pack["summary"]["verdict"] == "FAIL"
    assert any(err.startswith("P0_UNRESOLVED_FOR_GA:") for err in errors)

    ga_clean = copy.deepcopy(matrix)
    for ctrl in ga_clean["controls"]:
        if ctrl["status"] == "P0_PRE_GA":
            ctrl["status"] = "PROVEN_TODAY"
            ctrl["publicClaimAllowed"] = True
    clean_files = _passing_source_map(ga_clean)
    clean_pack, clean_errors = gate.evaluate_matrix(
        ga_clean, (contract_by_id, records, inputs),
        gate.SourceReader(lambda repo, path: clean_files.get((repo, path))),
    )
    assert clean_errors == []
    assert clean_pack["summary"]["verdict"] == "PASS"


def test_workflow_contract_runs_on_ubuntu_and_uploads_pack_and_receipt():
    wf = yaml.safe_load((ROOT / ".github/workflows/gate-ai-compliance.yml").read_text(encoding="utf-8"))
    assert wf["jobs"]["contract"]["runs-on"] == "ubuntu-latest"
    assert wf["jobs"]["compliance"]["runs-on"] == "ubuntu-latest"
    steps = wf["jobs"]["compliance"]["steps"]
    artifact_names = [s.get("with", {}).get("name") for s in steps if "upload-artifact" in str(s.get("uses", ""))]
    assert "ai-guardrails-evidence-pack" in artifact_names
    assert "release-promise-receipts" in artifact_names


def test_rc_release_and_promote_sign_and_attach_compliance_assets():
    for wf_name in ("rc-release.yml", "promote.yml"):
        text = (ROOT / ".github/workflows" / wf_name).read_text(encoding="utf-8")
        assert "tools/ai_compliance_gate.py" in text, wf_name
        assert "ai-guardrails-evidence-pack.json" in text, wf_name
        assert "ai-guardrails-evidence-pack.json.bundle" in text, wf_name
        assert "AI-GUARDRAILS-COMPLIANCE-CHECKLIST.md" in text, wf_name
        assert "AI-GUARDRAILS-COMPLIANCE-CHECKLIST.md.bundle" in text, wf_name
        assert "cosign sign-blob" in text, wf_name
