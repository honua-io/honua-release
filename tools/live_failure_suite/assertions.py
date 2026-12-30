"""Assertion probes and recorded-observation parsing for the live failure suite."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable

from .models import SELF_CHECK_RULE, WATCHDOG_RULE, AcknowledgedWrite, CaseObservation, ProbeResult

REDACTION_PATTERNS = (
    re.compile(r"arn:aws[a-z-]*:[^\s'\",)]*"),
    re.compile(r"https://sqs\.[^\s'\",)]*"),
    re.compile(r"\b[0-9]{12}\b"),
    re.compile(r"(?<![\w-])[0-9]{4}-[0-9]{4}-[0-9]{4}(?![\w-])"),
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


class DataProbe:
    """Records every write the service acknowledged, before and during a fault, and reads each one back afterwards."""

    def __init__(self, probe_id: str, transport: ProbeTransport) -> None:
        self.probe_id = probe_id
        self._transport = transport
        self._acknowledged: list[AcknowledgedWrite] = []

    def write(self, acknowledged_at: str) -> None:
        """Write one record; a write the service refuses raises and is not counted as acknowledged."""
        record_id = f"{self.probe_id}-{len(self._acknowledged) + 1}"
        record = {"probeId": record_id, "writtenAt": acknowledged_at}
        self._transport.write_record(record_id, record)
        self._acknowledged.append(AcknowledgedWrite(record_id, payload_checksum(record), acknowledged_at))

    def verify(self, verified_at: str, before_each_read: Callable[[], None] = lambda: None) -> ProbeResult:
        if not self._acknowledged:
            raise ValueError(f"data probe '{self.probe_id}' has no acknowledged write to verify")
        expected = {item.record_id: item.checksum for item in self._acknowledged}
        observed = {}
        for item in self._acknowledged:
            before_each_read()
            observed[item.record_id] = self._read_checksum(item.record_id)
        return ProbeResult(
            probe_id=self.probe_id,
            expected_checksum=payload_checksum(expected),
            observed_checksum=payload_checksum(observed),
            written_at=self._acknowledged[0].acknowledged_at,
            last_acknowledged_at=self._acknowledged[-1].acknowledged_at,
            verified_at=verified_at,
        )

    def _read_checksum(self, record_id: str) -> str:
        record = self._transport.read_record(record_id)
        return payload_checksum(record) if isinstance(record, dict) else ""


def parse_utc(value: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def observed_at(ended_at: str) -> str | None:
    """The time in the form a release gate reads; None when it is not known."""
    ended = parse_utc(ended_at)
    return ended.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ended else None


def titled_kind(rule: str, title: str) -> str:
    return f"{rule}: {title}"


def inbox_kind(finding: dict[str, Any]) -> str:
    """A finding's rule; a watchdog incident's stage and a self-check's subject matter as much."""
    rule = finding["rule"]
    if rule == SELF_CHECK_RULE:
        return titled_kind(rule, str((finding.get("subject") or {}).get("workloadId")))
    return titled_kind(rule, str(finding.get("title"))) if rule == WATCHDOG_RULE else rule


def ops_inbox_kinds_between(findings: list[dict[str, Any]], window: tuple[str, str]) -> tuple[str, ...]:
    """Kinds of the server's ops findings detected from the fault to the case's end; others are no evidence."""
    started, ended = (parse_utc(moment) for moment in window)
    if started is None or ended is None:
        raise ValueError("the case window must be two UTC timestamps")
    kinds: list[str] = []
    for finding in findings:
        rule = finding.get("rule")
        detected = parse_utc(str(finding.get("detectedAt", "")))
        if not isinstance(rule, str) or not rule or detected is None:
            raise ValueError("ops finding lacks a rule or a detectedAt timestamp")
        if started <= detected <= ended:
            kinds.append(inbox_kind(finding))
    return tuple(dict.fromkeys(kinds))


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
        last_acknowledged_at=str(raw.get("lastAcknowledgedAt", "")),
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


def _parse_cause_evidence(raw: Any) -> list[dict[str, Any]] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ValueError("causeEvidence must be a list of JSON objects")
    return raw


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
        recovery_clock=dict(data.get("recoveryClock") or {}),
        data_probe=_parse_probe(data.get("dataProbe")),
        operator_actions=data.get("operatorActions"),
        ops_inbox_entries=_parse_entries(data.get("opsInboxEntries")),
        extra_checks=_parse_extra_checks(data.get("extraChecks")),
        cause_evidence=_parse_cause_evidence(data.get("causeEvidence")),
        error=str(redact_value(data.get("error", ""))),
        stack_name=str(data.get("stackName", "")),
        started_at=str(data.get("startedAt", "")),
        ended_at=str(data.get("endedAt", "")),
        inconclusive=str(redact_value(data.get("inconclusive", ""))),
        fault_agent=data.get("faultAgent"),
        rig_faults=tuple(str(redact_value(item)) for item in data.get("rigFaults") or ()),
    )


def require_current_run(observations: dict[str, CaseObservation], stack_name: str, run_started_at: str) -> None:
    """Refuse observations from another stack or an earlier run; a replayed result proves nothing."""
    run_started = parse_utc(run_started_at)
    if run_started is None:
        raise ValueError("run start must be a UTC timestamp")
    for case_id, observation in observations.items():
        if not observation.executed:
            continue
        if observation.stack_name != stack_name:
            raise ValueError(f"observation '{case_id}' is not from stack '{stack_name}'")
        started = parse_utc(observation.started_at)
        if started is None or started < run_started:
            raise ValueError(f"observation '{case_id}' does not start within this run")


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
