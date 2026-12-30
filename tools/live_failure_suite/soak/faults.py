"""The weighted catalogue a soak draws from, and the faults it cannot inject yet."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Any

from ..assertions import titled_kind
from ..cases import (
    BAD_IMAGE_TOLERATED_INBOX_KINDS,
    CASES,
    TAG_SCOPE,
    TASK_KILL_TOLERATED_INBOX_KINDS,
    TASK_LOSS_TOLERATED_INBOX_KINDS,
)
from ..credential_rotation import CredentialRotation
from ..models import (
    WATCHDOG_RECOVERED_TITLE,
    WATCHDOG_RULE,
    CaseKind,
    CaseSpec,
    Expectation,
    InjectionKind,
    InjectionSpec,
    PassRule,
    StackVariant,
)
from ..procedures import BakeWindowRelease, DatabaseFailover, Procedure, RolledBackRelease, TaskKill
from .procedures import DatabaseStopped, TasksStopped, WorkerKilledMustFinish, overlapped
from .telling import AlarmHeld, PlainCause, WatchdogStopped

SECOND_TASK_LIMIT_SECONDS = CASES["ecs_task_kill"].pass_rule.max_recovery_seconds
# Alarms by their ids in the installer's template. A lost task rightly raises these while another one goes on serving.
DEGRADED_ALARMS = (
    "OpsAlarmUnhealthyTargets", "OpsAlarmTasksBelowMinimum", "OpsAlarmTargetLatency", "OpsAlarmTarget5xx",
    "OpsAlarmAlb5xx", "OpsAlarmEdge5xx", "OpsAlarmEdgeLatency")
# These say that nobody is served.
OUTAGE_ALARMS = (
    "OpsAlarmNoHealthyTargets", "OpsAlarmEdgeDown", "OpsAlarmPublicProbe", "OpsAlarmHeartbeat",
    "OpsAlarmReadinessHealthy", "OpsAlarmSiteDown")
SERVICE_LOSS_ALARMS = (*DEGRADED_ALARMS, *OUTAGE_ALARMS)
IMPORT_LOAD_ALARMS = (
    "OpsAlarmDatabaseCpu", "OpsAlarmDatabaseMemory", "OpsAlarmDatabaseReadLatency", "OpsAlarmDatabaseWriteLatency")
DATABASE_LOSS_ALARMS = (
    *SERVICE_LOSS_ALARMS, *IMPORT_LOAD_ALARMS, "OpsAlarmDatabaseConnections", "OpsAlarmSelfCheckFailures")
# A release that never serves anyone may be noticed only by its own tasks.
UNSERVED_RELEASE_ALARMS = ("OpsAlarmUnhealthyTargets", "OpsAlarmTasksBelowMinimum")
WATCHDOG_LOSS_ALARMS = ("OpsAlarmSiteDown", "WatchdogAlarmHeartbeat")
WATCHDOG_START_STAGES = ("diagnosed:database_unavailable", "diagnosed:database_stopped", "action:requested")


class ExpectedOutcome(str, Enum):
    HEALED = "healed"
    # The product may not fix this alone, so it must tell a person what is wrong.
    ESCALATED = "escalated"


@dataclass(frozen=True)
class Fault:
    spec: CaseSpec
    procedure: type[Procedure]
    weight: int
    # The time a plan sets aside, with the wait for a healthy install before it and for a quiet one after it.
    seconds: float
    # The alarms this fault explains. The ops inbox gives every alarm the same kind, so the kind cannot tell them apart.
    alarms: tuple[str, ...]
    outcome: ExpectedOutcome = ExpectedOutcome.HEALED
    at_most_once: bool = False
    may_overlap: bool = False
    # Explained as well where the install has only one task to lose.
    single_task_alarms: tuple[str, ...] = ()

    @property
    def fault_id(self) -> str:
        return self.spec.case_id

    def fits(self, variant: StackVariant) -> bool:
        return self.spec.required_stack_variant in (None, variant)

    def explained_alarms(self, variant: StackVariant) -> tuple[str, ...]:
        return self.alarms + (self.single_task_alarms if variant is StackVariant.STANDARD else ())

    def with_second_fault(self) -> Fault:
        rule = self.spec.pass_rule
        both = replace(
            rule,
            max_recovery_seconds=rule.max_recovery_seconds + SECOND_TASK_LIMIT_SECONDS,
            limit_is_provisional=True,
            tolerated_ops_inbox_kinds=(*rule.tolerated_ops_inbox_kinds, *TASK_KILL_TOLERATED_INBOX_KINDS),
            extra_assertions=(*rule.extra_assertions, "desired_count_restored"))
        return replace(self, spec=replace(self.spec, pass_rule=both), procedure=overlapped(self.procedure),
                       alarms=(*self.alarms, *DEGRADED_ALARMS),
                       single_task_alarms=(*self.single_task_alarms, *OUTAGE_ALARMS))


def _soak_case(case_id: str, injection: tuple[InjectionKind, str, dict[str, Any]], rule: PassRule) -> CaseSpec:
    kind, action, parameters = injection
    return CaseSpec(case_id, case_id.replace("_", " "), CaseKind.FAILURE, Expectation.PASS,
                    InjectionSpec(kind, action, TAG_SCOPE, parameters), rule)


def _healing_rule(seconds: float, told: str | None, tolerated: tuple[str, ...]) -> PassRule:
    return PassRule(
        max_recovery_seconds=seconds, limit_is_provisional=True, require_data_probe=True,
        require_zero_operator_action=True, expected_ops_inbox_kind=told, tolerated_ops_inbox_kinds=tolerated)


def _telling_rule(seconds: float) -> PassRule:
    return replace(_healing_rule(seconds, "cloudwatch-alarm", ()), extra_assertions=("told_in_plain_words",))


def _held_alarm(case_id: str, alarm: str, cause: PlainCause) -> Fault:
    spec = _soak_case(
        case_id, (InjectionKind.HELD_ALARM, "cloudwatch:SetAlarmState", {"alarm": alarm, "cause": cause}),
        _telling_rule(300.0))
    return Fault(spec, AlarmHeld, 2, 1500, (alarm,), ExpectedOutcome.ESCALATED)


def _worker_killed() -> CaseSpec:
    case = CASES["worker_killed_mid_job"]
    rule = replace(case.pass_rule, tolerated_ops_inbox_kinds=TASK_LOSS_TOLERATED_INBOX_KINDS,
                   extra_assertions=(*case.pass_rule.extra_assertions, "interrupted_jobs_finished"))
    return replace(case, pass_rule=rule)


def _whole_service_stopped() -> CaseSpec:
    rule = replace(_healing_rule(300.0, None, TASK_KILL_TOLERATED_INBOX_KINDS),
                   extra_assertions=("desired_count_restored",))
    return _soak_case("whole_service_stop", (InjectionKind.DIRECT_CALL, "ecs:StopTask", {}), rule)


def _database_stopped() -> CaseSpec:
    stages = tuple(titled_kind(WATCHDOG_RULE, f"Watchdog incident: {stage}") for stage in WATCHDOG_START_STAGES)
    rule = _healing_rule(2700.0, titled_kind(WATCHDOG_RULE, WATCHDOG_RECOVERED_TITLE),
                         (*CASES["database_failover"].pass_rule.tolerated_ops_inbox_kinds, *stages))
    return _soak_case("database_stopped", (InjectionKind.DIRECT_CALL, "rds:StopDBInstance", {}),
                      replace(rule, extra_assertions=("database_available",)))


def _crash_at_start() -> CaseSpec:
    rule = replace(CASES["bad_config_push"].pass_rule, cause_evidence=(), limit_is_provisional=True,
                   tolerated_ops_inbox_kinds=BAD_IMAGE_TOLERATED_INBOX_KINDS)
    return _soak_case("crash_at_start", (InjectionKind.CFN_CHANGE_SET, "cloudformation:ExecuteChangeSet", {
        "onStackFailure": "ROLLBACK", "parameterKey": "QualificationFault", "parameterValue": "CrashAtStart"}), rule)


# A site that is down has another cause and another remedy, so a text that offers both names neither.
WATCHDOG_SILENT = PlainCause(
    (("watchdog",), ("stopped", "not running", "not reporting", "no longer", "silent", "missing")),
    ("outage", "site is down", "site down", "unavailable"))
STORAGE_LOW = PlainCause(
    (("storage", "disk"), ("running out", "nearly full", "almost full", "low", "little")), ("healthy", "not low"))
CONNECTIONS_HIGH = PlainCause(
    (("connections",), ("running out", "too many", "exhausted", "near the limit", "close to the limit", "at the limit",
                        "nearly all", "almost all")), ("healthy", "below the limit"))


def _watchdog_stopped() -> CaseSpec:
    return _soak_case("watchdog_stopped", (InjectionKind.CFN_CHANGE_SET, "cloudformation:ExecuteChangeSet", {
        "onStackFailure": "ROLLBACK", "parameterKey": "QualificationFault", "parameterValue": "WatchdogStopped",
        "alarm": "OpsAlarmSiteDown", "cause": WATCHDOG_SILENT}), _telling_rule(900.0))


_FAULT_LIST = (
    Fault(CASES["ecs_task_kill"], TaskKill, 6, 900, DEGRADED_ALARMS, single_task_alarms=OUTAGE_ALARMS),
    Fault(_whole_service_stopped(), TasksStopped, 4, 1200, SERVICE_LOSS_ALARMS),
    Fault(_worker_killed(), WorkerKilledMustFinish, 3, 3600, (*DEGRADED_ALARMS, *IMPORT_LOAD_ALARMS),
          single_task_alarms=OUTAGE_ALARMS),
    Fault(CASES["database_failover"], DatabaseFailover, 5, 1800, DATABASE_LOSS_ALARMS, may_overlap=True),
    # The watchdog may act once in six hours, so a second stop in one soak would rightly stay unhealed.
    Fault(_database_stopped(), DatabaseStopped, 2, 4500, DATABASE_LOSS_ALARMS, at_most_once=True),
    Fault(CASES["bad_config_push"], RolledBackRelease, 3, 1500, UNSERVED_RELEASE_ALARMS, may_overlap=True),
    Fault(CASES["bad_image_deploy"], RolledBackRelease, 3, 1500, UNSERVED_RELEASE_ALARMS, may_overlap=True),
    Fault(_crash_at_start(), RolledBackRelease, 3, 1500, UNSERVED_RELEASE_ALARMS, may_overlap=True),
    Fault(CASES["bake_time_synthetic_probe"], BakeWindowRelease, 2, 1800, SERVICE_LOSS_ALARMS),
    Fault(CASES["expired_credential"], CredentialRotation, 2, 1800, SERVICE_LOSS_ALARMS),
    Fault(_watchdog_stopped(), WatchdogStopped, 2, 3600, WATCHDOG_LOSS_ALARMS, ExpectedOutcome.ESCALATED,
          at_most_once=True),
    _held_alarm("storage_nearly_full_alarm", "OpsAlarmDatabaseStorage", STORAGE_LOW),
    _held_alarm("connections_nearly_exhausted_alarm", "OpsAlarmDatabaseConnections", CONNECTIONS_HIGH),
)
FAULTS: dict[str, Fault] = {fault.fault_id: fault for fault in _FAULT_LIST}

_NEEDS_FIS = "an experiment template and a wider fault role boundary"
# Reported with every soak, so that a green one is not read as covering them.
HARD_WORKER_DEATH = "hard_worker_death"
NOT_COVERED: dict[str, str] = {
    HARD_WORKER_DEATH: "a SIGKILL from AWS FIS, whose agent the qualification package has to run beside the server",
    "database reboot without a standby": _NEEDS_FIS,
    "real connection exhaustion": "a gate-only client inside the install's network",
    "real full storage": "a gate-only client that fills the database; today only its alarm is held",
    "storage throttling": _NEEDS_FIS,
    "object storage errors": "a grant to deny the files bucket on a disposable install",
    "loss of a zone": _NEEDS_FIS,
    "network blackhole to the database": _NEEDS_FIS,
    "memory pressure": "a gate-only server fault that allocates memory",
    "CDN origin failure": "a gate-only origin fault, or a grant to change the disposable distribution",
    "wedged server and blocked probe": "procedures for the installer's existing gate-only faults",
    "certificate expiry": "a custom certificate on the disposable install; today only the release gate holds its alarm",
    "clock skew": "nothing in Fargate can change a task's clock",
    "delivery of the notification e-mail": "a second subscriber on the disposable install's alert topic",
}
