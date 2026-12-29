"""Direct fail-closed tests for tools/release_adversarial.py."""

import hashlib
import io
import zipfile

import release_adversarial as adversarial


def _zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buf.getvalue()


def _chaos_doc() -> dict:
    return {
        "row": "chaos",
        "faults": [
            {
                "id": fault_id,
                "telemetry": {"status": "PASS", "evidence": "alert observed"},
                "logging": {"status": "PASS", "evidence": "structured log observed"},
                "remediation": {"status": "PASS", "evidence": "service recovered"},
            }
            for fault_id in sorted(adversarial.FAULTS)
        ],
    }


def _whitehat_doc() -> dict:
    return {
        "row": "security-whitehat",
        "stackName": "honua-gate-whitehat-run1",
        "stackId": "stack-id-1",
        "openNewHighFindings": 0,
        "openNewCriticalFindings": 0,
        "_archivedReports": ["review-a.md", "review-b.md"],
        "reviews": [
            {"model": "claude-fable-5-2", "reviewer": "alpha", "report": "review-a.md",
             "source": True, "live": True, "status": "PASS"},
            {"model": "gpt-6-astra", "reviewer": "beta", "report": "review-b.md",
             "source": True, "live": True, "status": "PASS"},
        ],
    }


def test_archived_reports_verifies_digest_and_rejects_bad_names_sizes_and_duplicates():
    good = b"sanitized report"
    digest = hashlib.sha256(good).hexdigest()
    doc = {
        "reviews": [
            {"report": "review-a.md", "reportSha256": digest},
            {"report": "wrong-hash.md", "reportSha256": "0" * 64},
            {"report": "../escape.md", "reportSha256": digest},
            {"report": "Upper.md", "reportSha256": digest},
            {"report": "dup.md", "reportSha256": digest},
            {"report": "empty.md", "reportSha256": hashlib.sha256(b"").hexdigest()},
            {"report": "oversized.md", "reportSha256": hashlib.sha256(b"x" * 100_001).hexdigest()},
            {"report": 123, "reportSha256": digest},
        ]
    }
    blob = _zip_bytes([
        ("review-a.md", good),
        ("wrong-hash.md", good),
        ("../escape.md", good),
        ("Upper.md", good),
        ("dup.md", good),
        ("dup.md", good),
        ("empty.md", b""),
        ("oversized.md", b"x" * 100_001),
    ])
    assert adversarial.archived_reports(doc, blob) == ["review-a.md"]
    assert adversarial.archived_reports(doc, b"not-a-zip") == []


def test_valid_chaos_requires_all_faults_and_pass_evidence():
    doc = _chaos_doc()
    assert adversarial.valid(doc) is True

    missing = _chaos_doc()
    missing["faults"] = missing["faults"][:-1]
    assert adversarial.valid(missing) is False

    extra = _chaos_doc()
    extra["faults"].append(dict(extra["faults"][0], id="unknown"))
    assert adversarial.valid(extra) is False

    blank_evidence = _chaos_doc()
    blank_evidence["faults"][0]["telemetry"]["evidence"] = "   "
    assert adversarial.valid(blank_evidence) is False

    failed = _chaos_doc()
    failed["faults"][0]["remediation"]["status"] = "FAIL"
    assert adversarial.valid(failed) is False


def test_valid_whitehat_rejects_forged_fields_bool_counts_and_unverified_reports():
    doc = _whitehat_doc()
    assert adversarial.valid(doc) is True
    assert adversarial.valid({**doc, "stackName": "honua-gate-whitehat"}) is True

    for key, bad_value in (
        ("stackName", "honua-gate-other"),
        ("stackName", "honua-gate-whitehat/bad"),
        ("stackId", "   "),
        ("openNewHighFindings", False),
        ("openNewHighFindings", 1),
        ("openNewCriticalFindings", False),
        ("openNewCriticalFindings", 1),
        ("_archivedReports", ["review-a.md"]),
    ):
        assert adversarial.valid({**doc, key: bad_value}) is False, (key, bad_value)

    dup_model = _whitehat_doc()
    dup_model["reviews"][1]["model"] = dup_model["reviews"][0]["model"]
    assert adversarial.valid(dup_model) is False

    dup_reviewer = _whitehat_doc()
    dup_reviewer["reviews"][1]["reviewer"] = dup_reviewer["reviews"][0]["reviewer"]
    assert adversarial.valid(dup_reviewer) is False

    dup_report = _whitehat_doc()
    dup_report["reviews"][1]["report"] = dup_report["reviews"][0]["report"]
    assert adversarial.valid(dup_report) is False

    non_bool_source = _whitehat_doc()
    non_bool_source["reviews"][0]["source"] = 1
    assert adversarial.valid(non_bool_source) is False

    not_live = _whitehat_doc()
    not_live["reviews"][1]["live"] = False
    assert adversarial.valid(not_live) is False

    one_review = _whitehat_doc()
    one_review["reviews"] = one_review["reviews"][:1]
    assert adversarial.valid(one_review) is False
