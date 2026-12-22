#!/usr/bin/env python3
"""Fail-closed verifier for end-to-end alert delivery, findings, ops-inbox, and clear cycles."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime as dt
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

REPORT_SCHEMA = "honua.alert-delivery-report/v1"
BUNDLE_SCHEMA = "honua.alert-delivery-bundle/v1"
UNREDACTED_PATTERNS = (
    ("aws_arn", re.compile(r"arn:aws[a-z-]*:[^\s'\",)]*")),
    ("queue_url", re.compile(r"https://sqs\.[^\s'\",)]*")),
    ("email_address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("bearer_token", re.compile(r"(?i)\b(?:bearer\s+\S{8,}|(?:bearer|api[_-]?key|token|secret)\s*[:=]\s*[^\s'\",]{8,})")),
)
ALERT_STATES = frozenset({"ALARM", "needs_person", "alert", "firing"})
CLEAR_STATES = frozenset({"OK", "resolved", "clear"})


class AlertDeliveryError(ValueError):
    """Raised when an alert-delivery bundle fails verification."""


@dataclass(frozen=True)
class FaultWindow:
    stack_name: str
    incident_id: str
    started_at: dt.datetime
    recovered_at: dt.datetime | None
    sla_seconds: float
    requires_clear: bool


def _require_dict(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AlertDeliveryError(f"{path}: expected object")
    return value


def _require_str(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AlertDeliveryError(f"{path}: expected nonempty string")
    return value.strip()


def _parse_time(value: Any, path: str) -> dt.datetime:
    raw = _require_str(value, path)
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AlertDeliveryError(f"{path}: invalid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise AlertDeliveryError(f"{path}: timestamp must include timezone")
    return parsed.astimezone(dt.timezone.utc)


def find_unredacted_fields(value: Any, path: str = "$") -> list[str]:
    findings: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            findings.extend(find_unredacted_fields(item, f"{path}.{key}"))
        return findings
    if isinstance(value, list):
        for idx, item in enumerate(value):
            findings.extend(find_unredacted_fields(item, f"{path}[{idx}]"))
        return findings
    if isinstance(value, str):
        for label, pattern in UNREDACTED_PATTERNS:
            if pattern.search(value):
                findings.append(f"{path}: unredacted {label}")
    return findings


def _parse_window(data: Any) -> FaultWindow:
    raw = _require_dict(data, "faultWindow")
    stack = _require_str(raw.get("stackName"), "faultWindow.stackName")
    incident = _require_str(raw.get("incidentId"), "faultWindow.incidentId")
    started = _parse_time(raw.get("startedAt"), "faultWindow.startedAt")
    recovered_raw = raw.get("recoveredAt")
    recovered = _parse_time(recovered_raw, "faultWindow.recoveredAt") if recovered_raw is not None else None
    if recovered is not None and recovered < started:
        raise AlertDeliveryError("faultWindow.recoveredAt: precedes startedAt")
    sla = raw.get("slaSeconds")
    if type(sla) not in (int, float) or not math.isfinite(sla) or sla <= 0:
        raise AlertDeliveryError("faultWindow.slaSeconds: expected positive finite number")
    requires_clear = raw.get("requiresClear")
    if type(requires_clear) is not bool:
        raise AlertDeliveryError("faultWindow.requiresClear: expected boolean")
    if requires_clear and recovered is None:
        raise AlertDeliveryError("faultWindow.recoveredAt: required when requiresClear is true")
    return FaultWindow(stack, incident, started, recovered, float(sla), requires_clear)


def _notice_state(notice: dict[str, Any]) -> str:
    return str(notice.get("state") or notice.get("stage") or "").strip()


def _validate_notice(entry: Any, idx: int, expected_topic: str) -> dict[str, Any]:
    path = f"tapNotices[{idx}]"
    notice = _require_dict(entry, path)
    leaks = find_unredacted_fields(notice, path)
    if leaks:
        raise AlertDeliveryError("; ".join(leaks))
    message_id = _require_str(notice.get("messageId"), f"{path}.messageId")
    topic = _require_str(notice.get("topic"), f"{path}.topic")
    if topic != expected_topic:
        raise AlertDeliveryError(f"{path}.topic: expected {expected_topic}, got {topic}")
    sent_at = _parse_time(notice.get("timestamp"), f"{path}.timestamp")
    incident_id = _require_str(notice.get("incidentId"), f"{path}.incidentId")
    state = _notice_state(notice)
    if not state:
        raise AlertDeliveryError(f"{path}: missing state or stage")
    return {
        "messageId": message_id,
        "topic": topic,
        "timestamp": sent_at,
        "incidentId": incident_id,
        "state": state,
    }


def _check_delivery_latency(sent_at: dt.datetime, anchor: dt.datetime, window: FaultWindow) -> None:
    delay = (sent_at - anchor).total_seconds()
    if delay < 0:
        raise AlertDeliveryError("notification timestamp precedes expected trigger window")
    if delay > window.sla_seconds:
        raise AlertDeliveryError(
            f"notification delayed {delay:.1f}s beyond SLA bound of {window.sla_seconds:.1f}s"
        )


def _match_findings(records: Any, window: FaultWindow, alert_message_id: str) -> dict[str, Any]:
    if not isinstance(records, list) or not records:
        raise AlertDeliveryError("findingsRecords: missing observability-findings records")
    for idx, entry in enumerate(records):
        item = _require_dict(entry, f"findingsRecords[{idx}]")
        leaks = find_unredacted_fields(item, f"findingsRecords[{idx}]")
        if leaks:
            raise AlertDeliveryError("; ".join(leaks))
        if (item.get("incidentId") == window.incident_id
                and item.get("stackName") == window.stack_name
                and item.get("messageId") == alert_message_id):
            if item.get("status") not in ("open", "resolved"):
                raise AlertDeliveryError(f"findingsRecords[{idx}].status: invalid finding status")
            return item
    raise AlertDeliveryError("findingsRecords: no record matches delivered alert incident, stack, and messageId")


def _match_inbox(records: Any, window: FaultWindow, alert_message_id: str) -> dict[str, Any]:
    if not isinstance(records, list) or not records:
        raise AlertDeliveryError("inboxRecords: missing ops-inbox records")
    for idx, entry in enumerate(records):
        item = _require_dict(entry, f"inboxRecords[{idx}]")
        leaks = find_unredacted_fields(item, f"inboxRecords[{idx}]")
        if leaks:
            raise AlertDeliveryError("; ".join(leaks))
        if (item.get("incidentId") == window.incident_id
                and item.get("stackName") == window.stack_name
                and item.get("messageId") == alert_message_id):
            if item.get("deliveryStatus") != "delivered":
                raise AlertDeliveryError(f"inboxRecords[{idx}].deliveryStatus: expected delivered")
            return item
    raise AlertDeliveryError("inboxRecords: no record matches delivered alert incident, stack, and messageId")


def _verify_clear_cycle(notices: list[dict[str, Any]], window: FaultWindow, finding: dict[str, Any]) -> str | None:
    if not window.requires_clear:
        return None
    clears = [
        item for item in notices
        if item["incidentId"] == window.incident_id and item["state"] in CLEAR_STATES
    ]
    if not clears:
        raise AlertDeliveryError("missing auto-resolution/clear notification after recovery")
    assert window.recovered_at is not None
    clear = sorted(clears, key=lambda item: item["timestamp"])[0]
    _check_delivery_latency(clear["timestamp"], window.recovered_at, window)
    if finding.get("status") != "resolved":
        raise AlertDeliveryError("observability-findings record was not resolved on recovery")
    return clear["messageId"]


def verify_bundle(bundle: Any) -> dict[str, Any]:
    raw = _require_dict(bundle, "bundle")
    if raw.get("schema") != BUNDLE_SCHEMA:
        raise AlertDeliveryError(f"bundle.schema: expected {BUNDLE_SCHEMA}")
    if raw.get("skipped") is True:
        raise AlertDeliveryError("alert-delivery verification was skipped")
    if raw.get("collectorStatus") != "ok":
        raise AlertDeliveryError("alert-delivery collector did not complete cleanly")
    window = _parse_window(raw.get("faultWindow"))
    raw_notices = raw.get("tapNotices")
    if not isinstance(raw_notices, list) or not raw_notices:
        raise AlertDeliveryError("tapNotices: no delivered alert notices recorded")
    expected_topic = f"{window.stack_name}-operations"
    notices = [_validate_notice(entry, idx, expected_topic) for idx, entry in enumerate(raw_notices)]
    alerts = [
        item for item in notices
        if item["incidentId"] == window.incident_id and item["state"] in ALERT_STATES
    ]
    if not alerts:
        raise AlertDeliveryError("tapNotices: missing alert notification for incident")
    alert = sorted(alerts, key=lambda item: item["timestamp"])[0]
    _check_delivery_latency(alert["timestamp"], window.started_at, window)
    finding = _match_findings(raw.get("findingsRecords"), window, alert["messageId"])
    inbox = _match_inbox(raw.get("inboxRecords"), window, alert["messageId"])
    clear_id = _verify_clear_cycle(notices, window, finding)
    return {
        "schema": REPORT_SCHEMA,
        "status": "PASS",
        "stackName": window.stack_name,
        "incidentId": window.incident_id,
        "alertMessageId": alert["messageId"],
        "clearMessageId": clear_id,
        "alertDelaySeconds": round((alert["timestamp"] - window.started_at).total_seconds(), 2),
        "findingStatus": finding["status"],
        "inboxDeliveryStatus": inbox["deliveryStatus"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--report-out", type=Path)
    args = parser.parse_args(argv)
    try:
        payload = json.loads(args.bundle.read_text(encoding="utf-8"))
        report = verify_bundle(payload)
    except (AlertDeliveryError, OSError, ValueError) as exc:
        print(f"alert-delivery FAIL: {exc}", file=sys.stderr)
        return 1
    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"alert-delivery PASS: incident={report['incidentId']} alert={report['alertMessageId']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
