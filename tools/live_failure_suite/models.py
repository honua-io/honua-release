"""Data models and constants for the live failure and upgrade suite."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Any

from .cause_evidence import CauseEvidence

GATE_TAG_KEY = "HonuaGate"
GATE_TAG_VALUE = "true"
QUALIFICATION_TAG_KEY = "honua:qualification"
QUALIFICATION_TAG_VALUE = "true"
CHAOS_TARGET_TAG_KEY = "honua:chaos-target"
CHAOS_TARGET_TAG_VALUE = "true"
CHAOS_CASE_TAG_KEY = "honua:chaos-case"
STACK_NAME_TAG_KEY = "honua:stack-name"
STACK_ROLE_TAG_KEY = "honua:stack-role"
EPHEMERAL_STACK_ROLE_TAG_VALUE = "ephemeral-test"
LIFECYCLE_TAG_KEY = "honua:lifecycle"
LIFECYCLE_EPHEMERAL_TAG_VALUE = "ephemeral"
STACK_VARIANT_TAG_KEY = "honua:stack-variant"
STANDARD_VARIANT_TAG_VALUE = "standard"
HIGH_AVAILABILITY_VARIANT_TAG_VALUE = "high-availability"
DEFAULT_REGION = "us-east-1"
MONTHLY_BUDGET_LIMIT_USD = 150
DEFAULT_DEPLOYMENT_STRATEGY = "rolling"

INSTALL_LOGICAL_ID = "LaunchStack"
SELF_CHECK_RULE = "self-check-unavailable"
WATCHDOG_RULE = "watchdog-incident"
WATCHDOG_RECOVERED_TITLE = "Watchdog incident: recovered"

GATE_STACK_NAME_RE = re.compile(r"^honua-gate-[1-9][0-9]*$")
IMAGE_URI_RE = re.compile(r"^[^\s,]+@sha256:[0-9a-f]{64}$")
DB_PASSWORD_GENERATION_RE = re.compile(r"^[a-z0-9-]{0,32}$")

REQUIRED_ASSERTIONS = (
    "recovery_time",
    "data_integrity_probe",
    "no_operator_action",
    "ops_inbox_entry",
)
CAUSE_EVIDENCE_ASSERTION = "cause_evidence"


class StackVariant(str, Enum):
    STANDARD = STANDARD_VARIANT_TAG_VALUE
    HIGH_AVAILABILITY = HIGH_AVAILABILITY_VARIANT_TAG_VALUE
    # A standard install whose server task also carries the agent that can kill the server.
    HARD_KILL = "hard-kill"

    @property
    def template_value(self) -> str:
        """The variant as the installer's templates know it."""
        return StackVariant.STANDARD.value if self is StackVariant.HARD_KILL else self.value


class CaseKind(str, Enum):
    FAILURE = "failure"
    BAKE_PROBE = "bake_probe"
    UPGRADE = "upgrade"


class Expectation(str, Enum):
    PASS = "pass"
    EXPECTED_FAIL = "expected_fail"


class InjectionKind(str, Enum):
    FIS_EXPERIMENT = "fis_experiment"
    CFN_CHANGE_SET = "cfn_change_set"
    WORKER_MID_JOB = "worker_mid_job"
    CREDENTIAL_ROTATION = "credential_rotation"
    BAKE_TIME_PROBE = "bake_time_probe"
    DIRECT_CALL = "direct_call"
    HELD_ALARM = "held_alarm"
    S3_BUCKET_POLICY = "s3_bucket_policy"


class OutcomeStatus(str, Enum):
    PASS = "pass"
    EXPECTED_FAIL = "expected_fail"
    UNEXPECTED_FAIL = "unexpected_fail"
    UNEXPECTED_PASS = "unexpected_pass"
    SKIPPED = "skipped"
    MISSING_ASSERTION = "missing_assertion"
    # The fault interrupted nothing, so the case shows neither that the product recovers nor that it does not.
    INCONCLUSIVE = "inconclusive"
    # AWS refused a call to the suite's own role, so the case says nothing certain about the product.
    RIG_FAULT = "rig_fault"


@dataclass(frozen=True)
class InjectionSpec:
    kind: InjectionKind
    action_id: str
    target_scope: dict[str, str] = field(default_factory=dict)
    parameters: dict[str, Any] = field(default_factory=dict)
    description: str = ""


@dataclass(frozen=True)
class PassRule:
    max_recovery_seconds: float
    require_data_probe: bool
    require_zero_operator_action: bool
    expected_ops_inbox_kind: str | None
    extra_assertions: tuple[str, ...] = ()
    expected_failure_assertions: tuple[str, ...] = ()
    required_failure_assertions: tuple[str, ...] = ()
    tolerated_ops_inbox_kinds: tuple[str, ...] = ()
    # An estimate that the first live run to measure the case replaces.
    limit_is_provisional: bool = False
    cause_evidence: tuple[CauseEvidence, ...] = ()

    @property
    def recovery_limit(self) -> dict[str, Any]:
        return {"seconds": self.max_recovery_seconds, "provisional": self.limit_is_provisional}

    def required_assertions(self) -> tuple[str, ...]:
        base = list(REQUIRED_ASSERTIONS)
        for name in self.extra_assertions:
            if name not in base:
                base.append(name)
        if self.cause_evidence:
            base.append(CAUSE_EVIDENCE_ASSERTION)
        return tuple(base)


@dataclass(frozen=True)
class CaseSpec:
    case_id: str
    title: str
    kind: CaseKind
    expectation: Expectation
    injection: InjectionSpec
    pass_rule: PassRule
    required_stack_variant: StackVariant | None = None
    expectation_note: str = ""


@dataclass(frozen=True)
class AcknowledgedWrite:
    record_id: str
    checksum: str
    acknowledged_at: str


@dataclass(frozen=True)
class ProbeResult:
    probe_id: str
    expected_checksum: str
    observed_checksum: str
    written_at: str
    last_acknowledged_at: str
    verified_at: str

    @property
    def matched(self) -> bool:
        return bool(self.expected_checksum) and self.expected_checksum == self.observed_checksum


@dataclass(frozen=True)
class AssertionResult:
    name: str
    executed: bool
    passed: bool
    detail: str = ""
    measured: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "executed": self.executed,
            "passed": self.passed,
            "detail": self.detail,
            "measured": self.measured,
        }


def seconds_since_fault(clock: dict[str, Any]) -> Any:
    """The whole time a case that judges only part of it measured; None for a case that judges it all."""
    return clock.get("secondsSinceExperimentRequested", clock.get("secondsSinceUpdateStarted"))


@dataclass(frozen=True)
class CaseObservation:
    case_id: str
    executed: bool
    skipped_reason: str = ""
    recovery_seconds: float | None = None
    data_probe: ProbeResult | None = None
    operator_actions: int | None = None
    ops_inbox_entries: tuple[str, ...] | None = None
    extra_checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    error: str = ""
    stack_name: str = ""
    started_at: str = ""
    ended_at: str = ""
    recovery_clock: dict[str, Any] = field(default_factory=dict)
    # How the server's task differs from a customer's, as create-install recorded it; none for an ordinary install.
    fault_agent: dict[str, Any] | None = None
    # Why the fault proved nothing; empty when it did what the case needs.
    inconclusive: str = ""
    # What the summary records beside the verdict. No verdict rests on it.
    notes: dict[str, Any] = field(default_factory=dict)
    # One judgement for each cause evidence of the case, as the evidence judge returned them.
    cause_evidence: list[dict[str, Any]] | None = None
    # What AWS refused the suite's own role during the case.
    rig_faults: tuple[str, ...] = ()
    # The entries the case answers for, in full and redacted.
    ops_inbox_records: tuple[dict[str, Any], ...] = ()
    repeated_inbox_kinds: dict[str, int] = field(default_factory=dict)
    phases: tuple[dict[str, Any], ...] = ()

    @property
    def seconds_to_recover(self) -> Any:
        """From the fault mark, wherever the judged recovery time starts."""
        since_fault = seconds_since_fault(self.recovery_clock)
        return self.recovery_seconds if since_fault is None else since_fault


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    kind: CaseKind
    expectation: Expectation
    status: OutcomeStatus
    assertions: tuple[AssertionResult, ...]
    recovery_limit: dict[str, Any]
    missing_assertions: tuple[str, ...] = ()
    error: str = ""
    recovery_seconds: float | None = None
    expectation_note: str = ""
    recovery_clock: dict[str, Any] = field(default_factory=dict)
    notes: dict[str, Any] = field(default_factory=dict)
    executed: bool = True
    rig_faults: tuple[str, ...] = ()
    ops_inbox_records: tuple[dict[str, Any], ...] = ()
    phases: tuple[dict[str, Any], ...] = ()
    observed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "caseId": self.case_id,
            "observedAt": self.observed_at,
            "kind": self.kind.value,
            "expectation": self.expectation.value,
            "status": self.status.value,
            "recoverySeconds": self.recovery_seconds,
            "recoveryLimit": self.recovery_limit,
            "recoveryClock": self.recovery_clock,
            "missingAssertions": list(self.missing_assertions),
            "assertions": [item.to_dict() for item in self.assertions],
            "error": self.error,
            "expectationNote": self.expectation_note,
            "notes": self.notes,
            "executed": self.executed,
            "rigFaults": list(self.rig_faults),
            "opsInboxEntries": list(self.ops_inbox_records),
            "phases": list(self.phases),
        }


@dataclass(frozen=True)
class SuiteSummary:
    overall: str
    exit_code: int
    planned_count: int
    executed_count: int
    counts: dict[str, int]
    reasons: tuple[str, ...]
    results: tuple[CaseResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "honua.live-failure-suite/v1",
            "overall": self.overall,
            "exitCode": self.exit_code,
            "plannedCount": self.planned_count,
            "executedCount": self.executed_count,
            "counts": dict(self.counts),
            "reasons": list(self.reasons),
            "cases": [item.to_dict() for item in self.results],
        }
