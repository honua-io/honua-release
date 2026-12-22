"""Assertion probes and recorded-observation parsing for the live failure suite."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable

from .models import CaseObservation, PendingProbe, ProbeResult

REDACTION_PATTERNS = (
    re.compile(r"arn:aws[a-z-]*:[^\s'\",)]*"),
    re.compile(r"https://sqs\.[^\s'\",)]*"),
    re.compile(r"\b[0-9]{12}\b"),
)


def redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: redact_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        for pattern in REDACTION_PATTERNS:
            value = pattern.sub("<redacted>", value)
    return value


def payload_checksum(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


@dataclass(frozen=True)
class ProbeTransport:
    write_record: Callable[[str, dict[str, Any]], None]
    read_record: Callable[[str], dict[str, Any] | None]
    delete_record: Callable[[str], None]


def create_data_probe(
    probe_id: str,
    transport: ProbeTransport,
    written_at: str,
) -> PendingProbe:
    """Write a deterministic probe record before injection and retain it until verification."""
    record = {"probeId": probe_id, "writtenAt": written_at}
    expected = payload_checksum(record)
    transport.write_record(probe_id, record)
    return PendingProbe(probe_id=probe_id, expected_checksum=expected, written_at=written_at)


def verify_data_probe(
    pending: PendingProbe,
    transport: ProbeTransport,
    verified_at: str,
) -> ProbeResult:
    """Verify the retained probe record after recovery, then clean it up."""
    try:
        observed_record = transport.read_record(pending.probe_id)
        observed = payload_checksum(observed_record) if isinstance(observed_record, dict) else ""
    finally:
        try:
            transport.delete_record(pending.probe_id)
        except Exception:
            pass
    return ProbeResult(
        probe_id=pending.probe_id,
        expected_checksum=pending.expected_checksum,
        observed_checksum=observed,
        written_at=pending.written_at,
        verified_at=verified_at,
    )


def match_ops_inbox_entries(
    expected_kind: str,
    notices: list[dict[str, Any]],
    findings: list[dict[str, Any]],
) -> tuple[str, ...]:
    """Collect observed ops-inbox kinds from notification tap notices and findings."""
    found: list[str] = []
    for item in notices:
        if not isinstance(item, dict):
            continue
        stage = item.get("stage")
        kind = item.get("kind")
        if isinstance(stage, str) and stage:
            found.append(stage)
        if isinstance(kind, str) and kind:
            found.append(kind)
    for item in findings:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if isinstance(kind, str) and kind:
            found.append(kind)
    return tuple(dict.fromkeys(found))


def _parse_probe(raw: Any) -> ProbeResult | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("dataProbe must be a JSON object")
    expected = raw.get("expectedChecksum")
    observed = raw.get("observedChecksum")
    if not isinstance(expected, str) or not expected or not isinstance(observed, str) or not observed:
        raise ValueError("dataProbe checksums must be non-empty strings")
    return ProbeResult(
        probe_id=str(raw.get("probeId", "")),
        expected_checksum=expected,
        observed_checksum=observed,
        written_at=str(raw.get("writtenAt", "")),
        verified_at=str(raw.get("verifiedAt", "")),
    )


def _parse_entries(raw: Any) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError("opsInboxEntries must be a list of strings")
    return tuple(raw)


def _parse_extra_checks(raw: Any) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("extraChecks must be a JSON object")
    return {str(key): dict(val) for key, val in raw.items() if isinstance(val, dict)}


def observation_from_dict(data: dict[str, Any]) -> CaseObservation:
    case_id = data.get("caseId")
    if not isinstance(case_id, str) or not case_id:
        raise ValueError("observation missing non-empty caseId")
    executed = data.get("executed")
    if not isinstance(executed, bool):
        raise ValueError(f"observation '{case_id}' missing boolean executed flag")
    return CaseObservation(
        case_id=case_id,
        executed=executed,
        skipped_reason=str(data.get("skippedReason", "")),
        recovery_seconds=data.get("recoverySeconds"),
        data_probe=_parse_probe(data.get("dataProbe")),
        operator_actions=data.get("operatorActions"),
        ops_inbox_entries=_parse_entries(data.get("opsInboxEntries")),
        extra_checks=_parse_extra_checks(data.get("extraChecks")),
        error=str(redact_value(data.get("error", ""))),
        stack_name=str(data.get("stackName", "")),
        started_at=str(data.get("startedAt", "")),
        ended_at=str(data.get("endedAt", "")),
    )


def load_observations_file(path: Path) -> dict[str, CaseObservation]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("observations"), list):
        items = raw["observations"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("observations file must be a JSON list or contain an 'observations' list")
    parsed: dict[str, CaseObservation] = {}
    for entry in items:
        if not isinstance(entry, dict):
            raise ValueError("each observation entry must be a JSON object")
        obs = observation_from_dict(entry)
        if obs.case_id in parsed:
            raise ValueError(f"duplicate observation for case '{obs.case_id}'")
        parsed[obs.case_id] = obs
    return parsed
