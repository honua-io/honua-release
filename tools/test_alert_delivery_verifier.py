"""Offline fail-closed unit tests for end-to-end alert-delivery verification."""
from __future__ import annotations

import copy
import json

import pytest

import alert_delivery_verifier as verifier


def _healthy_bundle() -> dict:
    return {
        "schema": verifier.BUNDLE_SCHEMA,
        "skipped": False,
        "collectorStatus": "ok",
        "faultWindow": {
            "stackName": "honua-gate-42",
            "incidentId": "inc-42",
            "startedAt": "2026-12-01T12:00:00Z",
            "recoveredAt": "2026-12-01T12:04:00Z",
            "slaSeconds": 120,
            "requiresClear": True,
        },
        "tapNotices": [
            {
                "messageId": "msg-alert-1",
                "topic": "honua-gate-42-operations",
                "timestamp": "2026-12-01T12:00:45Z",
                "incidentId": "inc-42",
                "state": "ALARM",
            },
            {
                "messageId": "msg-clear-1",
                "topic": "honua-gate-42-operations",
                "timestamp": "2026-12-01T12:04:30Z",
                "incidentId": "inc-42",
                "state": "OK",
            },
        ],
        "findingsRecords": [
            {
                "incidentId": "inc-42",
                "stackName": "honua-gate-42",
                "messageId": "msg-alert-1",
                "status": "resolved",
            }
        ],
        "inboxRecords": [
            {
                "incidentId": "inc-42",
                "stackName": "honua-gate-42",
                "messageId": "msg-alert-1",
                "deliveryStatus": "delivered",
            }
        ],
    }


def test_healthy_alert_and_clear_cycle_exits_zero(tmp_path):
    bundle_path = tmp_path / "bundle.json"
    report_path = tmp_path / "report.json"
    bundle_path.write_text(json.dumps(_healthy_bundle()), encoding="utf-8")
    rc = verifier.main(["--bundle", str(bundle_path), "--report-out", str(report_path)])
    assert rc == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "PASS"
    assert report["alertMessageId"] == "msg-alert-1"
    assert report["clearMessageId"] == "msg-clear-1"
    assert report["alertDelaySeconds"] == 45.0


@pytest.mark.parametrize(("mutate", "match"), [
    (lambda b: b.update(skipped=True), "skipped"),
    (lambda b: b.update(collectorStatus="crashed"), "collector"),
    (lambda b: b.update(tapNotices=[]), "no delivered alert notices"),
    (lambda b: b["tapNotices"].pop(0), "missing alert notification"),
    (lambda b: b["tapNotices"][0].update(timestamp="2026-12-01T12:03:30Z"), "beyond SLA bound"),
    (lambda b: b["tapNotices"][0].update(timestamp="2026-12-01T11:59:00Z"), "precedes expected"),
    (lambda b: b["tapNotices"][0].update(topic="other-stack-operations"), "topic"),
    (lambda b: b["tapNotices"][0].update(messageId=""), "messageId"),
    (lambda b: b["tapNotices"][0].update(note="arn:aws:sns:us-east-1:000000000000:secret"), "unredacted aws_arn"),
    (lambda b: b["tapNotices"][0].update(note="https://sqs.us-east-1.amazonaws.com/000000000000/q"), "unredacted queue_url"),
    (lambda b: b["tapNotices"][0].update(note="ops@example.com"), "unredacted email_address"),
    (lambda b: b["tapNotices"][0].update(note="api_key=supersecretvalue"), "unredacted bearer_token"),
    (lambda b: b["tapNotices"][0].update(note="Authorization: Bearer eyJhbGciOiJIUzI1NiJ9"), "unredacted bearer_token"),
    (lambda b: b["findingsRecords"][0].update(incidentId="wrong"), "findingsRecords: no record"),
    (lambda b: b["findingsRecords"].clear(), "missing observability-findings"),
    (lambda b: b["inboxRecords"][0].update(messageId="wrong"), "inboxRecords: no record"),
    (lambda b: b["inboxRecords"][0].update(deliveryStatus="dead-letter"), "expected delivered"),
    (lambda b: b["inboxRecords"].clear(), "missing ops-inbox"),
    (lambda b: b["tapNotices"].pop(1), "missing auto-resolution/clear"),
    (lambda b: b["tapNotices"][1].update(timestamp="2026-12-01T12:07:30Z"), "beyond SLA bound"),
    (lambda b: b["findingsRecords"][0].update(status="open"), "not resolved on recovery"),
])
def test_incomplete_or_invalid_alert_cycles_fail_closed(tmp_path, mutate, match):
    bundle = copy.deepcopy(_healthy_bundle())
    mutate(bundle)
    with pytest.raises(verifier.AlertDeliveryError, match=match):
        verifier.verify_bundle(bundle)
    bundle_path = tmp_path / "bad.json"
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    assert verifier.main(["--bundle", str(bundle_path)]) == 1


def test_empty_or_missing_bundle_fails_closed(tmp_path):
    empty_path = tmp_path / "empty.json"
    empty_path.write_text("{}", encoding="utf-8")
    assert verifier.main(["--bundle", str(empty_path)]) == 1
    assert verifier.main(["--bundle", str(tmp_path / "missing.json")]) == 1
