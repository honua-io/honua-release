import json
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "collect_candidate_evidence", Path(__file__).with_name("collect-candidate-evidence.py")
)
_module = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_module)
collect = _module.collect
CandidateIdentity = _module.CandidateIdentity
PythonCertification = _module.PythonCertification


SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
CANDIDATE = CandidateIdentity(DIGEST, SHA)
NOW = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)


def _write(root: Path, name: str, *, digest: str = DIGEST, source: str = SHA, generated: str = "2026-09-04T11:00:00Z") -> None:
    folder = root / name
    folder.mkdir()
    receipt = folder / "receipt.json"
    receipt.write_text(json.dumps({
        "candidate": {"image_digest": digest, "source_sha": source},
        "generatedAt": generated,
    }) + "\n")
    (folder / "metadata.json").write_text(json.dumps({
        "id": name, "runId": "1", "runAttempt": "1", "artifactId": "2", "receipt": str(receipt),
    }) + "\n")


def test_all_required_receipts_bound_to_candidate_pass(tmp_path):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name)
    result = collect(tmp_path, CANDIDATE, NOW)
    assert result["status"] == "pass"


def test_wrong_digest_fails_closed(tmp_path):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name, digest=("sha256:" + "c" * 64 if name == "realtime" else DIGEST))
    result = collect(tmp_path, CANDIDATE, NOW)
    row = next(row for row in result["evidence"] if row["id"] == "realtime")
    assert result["status"] == "fail"
    assert any("does not name candidate digest" in error for error in row["errors"])


def test_conflicting_source_revision_fails_closed(tmp_path):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name)
    receipt_path = tmp_path / "realtime" / "receipt.json"
    receipt = json.loads(receipt_path.read_text())
    receipt["cells"] = [{"source_sha": "c" * 40}]
    receipt_path.write_text(json.dumps(receipt) + "\n")

    result = collect(tmp_path, CANDIDATE, NOW)
    row = next(row for row in result["evidence"] if row["id"] == "realtime")
    assert result["status"] == "fail"
    assert any("cells[0].source_sha" in error for error in row["errors"])


def test_missing_receipt_fails_closed(tmp_path):
    for name in ("realtime", "sdk-python", "protocol-grpc"):
        _write(tmp_path, name)
    result = collect(tmp_path, CANDIDATE, NOW)
    assert result["status"] == "fail"
    missing = next(row for row in result["evidence"] if row["id"] == "protocol-mcp")
    assert "required post-candidate receipt is missing" in missing["errors"]


def test_stale_receipt_fails_closed(tmp_path):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name, generated="2026-09-02T11:00:00Z")
    result = collect(tmp_path, CANDIDATE, NOW)
    assert result["status"] == "fail"
    assert all("receipt is stale" in error for row in result["evidence"] for error in row["errors"])


import pytest


def test_status_fail_and_non_pass_result_fail_closed(tmp_path):
    for field, value in (("status", "fail"), ("result", "blocked")):
        root = tmp_path / field
        root.mkdir()
        for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
            _write(root, name)
        path = root / "realtime" / "receipt.json"
        doc = json.loads(path.read_text())
        doc[field] = value
        path.write_text(json.dumps(doc) + "\n")
        result = collect(root, CANDIDATE, NOW)
        row = next(row for row in result["evidence"] if row["id"] == "realtime")
        assert result["status"] == "fail"
        assert any(f"receipt {field} is not pass" in err for err in row["errors"])


@pytest.mark.parametrize("bad_identity", ["not-a-digest", "other@sha256:" + "c" * 64, None, {}])
def test_non_digest_or_conflicting_identity_fails_closed(tmp_path, bad_identity):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name)
    path = tmp_path / "realtime" / "receipt.json"
    doc = json.loads(path.read_text())
    doc["server_image"] = bad_identity
    path.write_text(json.dumps(doc) + "\n")
    result = collect(tmp_path, CANDIDATE, NOW)
    row = next(row for row in result["evidence"] if row["id"] == "realtime")
    assert result["status"] == "fail"
    assert any("server_image" in err for err in row["errors"])


def test_stale_nested_timestamp_fails_closed(tmp_path):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name)
    path = tmp_path / "realtime" / "receipt.json"
    doc = json.loads(path.read_text())
    doc["nested"] = {"generated_at": "2026-09-01T00:00:00Z"}
    path.write_text(json.dumps(doc) + "\n")
    result = collect(tmp_path, CANDIDATE, NOW)
    row = next(row for row in result["evidence"] if row["id"] == "realtime")
    assert result["status"] == "fail"
    assert any("nested.generated_at" in err and "stale" in err for err in row["errors"])


@pytest.mark.parametrize("generated,expected", [
    ("2026-09-04T12:10:00Z", "future"),
    ("2026-09-04T11:00:00", "no timezone"),
    ("not-a-timestamp", "not RFC3339"),
    (None, "is missing"),
])
def test_invalid_or_future_timestamps_fail_closed(tmp_path, generated, expected):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name, generated=generated if name == "realtime" else "2026-09-04T11:00:00Z")
    result = collect(tmp_path, CANDIDATE, NOW)
    row = next(row for row in result["evidence"] if row["id"] == "realtime")
    assert result["status"] == "fail"
    assert any(expected in err for err in row["errors"])


@pytest.mark.parametrize("field", ["runId", "runAttempt", "artifactId"])
def test_missing_dispatcher_metadata_identity_fails_closed(tmp_path, field):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name)
    meta_path = tmp_path / "realtime" / "metadata.json"
    meta = json.loads(meta_path.read_text())
    meta.pop(field)
    meta_path.write_text(json.dumps(meta) + "\n")
    result = collect(tmp_path, CANDIDATE, NOW)
    row = next(row for row in result["evidence"] if row["id"] == "realtime")
    assert result["status"] == "fail"
    assert any("immutable run/artifact identity" in err for err in row["errors"])


@pytest.mark.parametrize("raw", ["", "{broken", "[]"])
def test_empty_or_corrupt_receipt_fails_closed(tmp_path, raw):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name)
    (tmp_path / "realtime" / "receipt.json").write_text(raw)
    result = collect(tmp_path, CANDIDATE, NOW)
    assert result["status"] == "fail"


def test_python_receipt_must_match_manifest_wheel_and_requirements(tmp_path):
    for name in ("realtime", "sdk-python", "protocol-grpc", "protocol-mcp"):
        _write(tmp_path, name)
    wheel = {
        "version": "0.3.2",
        "filename": "honua_sdk-0.3.2-py3-none-any.whl",
        "digest": "sha256:" + "c" * 64,
        "sourceSha": "d" * 40,
    }
    revision = "requirements-v1"
    package = {"filename": wheel["filename"], "sha256": "c" * 64, "source": "pypi"}
    observation = {
        "client_version": wheel["version"],
        "producer_source_sha": wheel["sourceSha"],
        "client_package": package,
    }
    identity = {**observation, "requirements_revision": revision}
    observation.update(result="pass", evidence_receipt={"identity": identity})
    skip = {**observation, "result": "skip", "evidence_receipt": None}
    path = tmp_path / "sdk-python" / "receipt.json"
    receipt = json.loads(path.read_text())
    receipt.update(requirements_revision=revision, observations=[observation])
    cases = [
        ({}, "pass"),
        ({"observations": [observation, skip]}, "pass"),
        ({"observations": [{**observation, "evidence_receipt": None}]}, "fail"),
        ({"requirements_revision": "stale"}, "fail"),
        ({"observations": []}, "fail"),
        ({"observations": [observation, {**observation, "producer_source_sha": SHA}]}, "fail"),
        ({"observations": [{**observation, "client_package": {**package, "sha256": "e" * 64}}]}, "fail"),
    ]
    for mismatched_package in (
        {**package, "sha256": "e" * 64},
        {**package, "source": "other"},
        {key: value for key, value in package.items() if key != "source"},
    ):
        wrong_receipt = {"identity": {**identity, "client_package": mismatched_package}}
        cases.append(({"observations": [{**observation, "evidence_receipt": wrong_receipt}]}, "fail"))
        cases.append(({"observations": [{**observation, "client_package": mismatched_package}]}, "fail"))
    for changes, expected in cases:
        path.write_text(json.dumps({**receipt, **changes}))
        result = collect(
            tmp_path, CANDIDATE, NOW, PythonCertification(wheel, revision),
        )
        assert result["status"] == expected, result
