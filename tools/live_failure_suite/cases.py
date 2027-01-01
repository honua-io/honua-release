"""Case catalogue for failure, bake-time probe, and non-schema upgrade cases."""

from __future__ import annotations

from .assertions import titled_kind
from .cause_catalogue import CAUSE_EVIDENCE
from .injectors import KILL_ACTION
from .models import (
    CHAOS_TARGET_TAG_KEY,
    CHAOS_TARGET_TAG_VALUE,
    DEFAULT_DEPLOYMENT_STRATEGY,
    GATE_TAG_KEY,
    GATE_TAG_VALUE,
    HIGH_AVAILABILITY_VARIANT_TAG_VALUE,
    STACK_VARIANT_TAG_KEY,
    STANDARD_VARIANT_TAG_VALUE,
    SELF_CHECK_RULE,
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

TAG_SCOPE = {GATE_TAG_KEY: GATE_TAG_VALUE, CHAOS_TARGET_TAG_KEY: CHAOS_TARGET_TAG_VALUE}
HA_TAG_SCOPE = {**TAG_SCOPE, STACK_VARIANT_TAG_KEY: HIGH_AVAILABILITY_VARIANT_TAG_VALUE}
STANDARD_TAG_SCOPE = {**TAG_SCOPE, STACK_VARIANT_TAG_KEY: STANDARD_VARIANT_TAG_VALUE}

# The server raises no finding for a task stopped through the ECS API, but losing the only healthy task may trip an alarm.
TASK_LOSS_TOLERATED_INBOX_KINDS = ("cloudwatch-alarm",)
# The watchdog reports an outage from its third failed minute, which a recovery inside the limit can still reach.
# Its other notices mean that it had to act, needs a person or cannot tell, so they are never tolerated.
OUTAGE_WATCHDOG_KINDS = tuple(titled_kind(WATCHDOG_RULE, title) for title in (
    "Watchdog incident: diagnosed:tasks_unhealthy",
    "Watchdog incident: diagnosed:deployment_unknown",
    WATCHDOG_RECOVERED_TITLE,
))
TASK_KILL_TOLERATED_INBOX_KINDS = (*TASK_LOSS_TOLERATED_INBOX_KINDS, *OUTAGE_WATCHDOG_KINDS)
# The server reports the restart that is part of a failover as well, and the self-checks that read the database.
FAILOVER_TOLERATED_INBOX_KINDS = (
    *TASK_KILL_TOLERATED_INBOX_KINDS, "rds-availability",
    titled_kind(WATCHDOG_RULE, "Watchdog incident: diagnosed:database_unavailable"),
    *(titled_kind(SELF_CHECK_RULE, component) for component in ("sign-in-providers", "sign-in-failures")))
# Tasks of an image that cannot start are reported one by one, besides the failed deployment.
BAD_IMAGE_TOLERATED_INBOX_KINDS = (
    "cloudwatch-alarm", "ecs-task-stopped", "image-pull-failed", "ecs-task-crash-loop")
# An import the server gives up on must be reported; one that completes must not be.
JOB_LOSS_TOLERATED_INBOX_KINDS = (*TASK_LOSS_TOLERATED_INBOX_KINDS, "background-job-failed")

_CASE_LIST: tuple[CaseSpec, ...] = (
    CaseSpec(
        case_id="ecs_task_kill",
        title="ECS task kill recovers automatically",
        kind=CaseKind.FAILURE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.FIS_EXPERIMENT,
            action_id="aws:ecs:stop-task",
            target_scope=TAG_SCOPE,
            parameters={"stopCount": 1},
            description="Stop one tagged ECS task via FIS and wait for service replacement.",
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["ecs_task_kill"],
            max_recovery_seconds=180.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind=None,
            tolerated_ops_inbox_kinds=TASK_KILL_TOLERATED_INBOX_KINDS,
            extra_assertions=("desired_count_restored",),
        ),
    ),
    CaseSpec(
        case_id="database_failover",
        title="Multi-AZ database failover reconnects without data loss",
        kind=CaseKind.FAILURE,
        expectation=Expectation.PASS,
        required_stack_variant=StackVariant.HIGH_AVAILABILITY,
        injection=InjectionSpec(
            kind=InjectionKind.FIS_EXPERIMENT,
            action_id="aws:rds:reboot-db-instances",
            target_scope=HA_TAG_SCOPE,
            parameters={
                "forceFailover": True,
                "requiredStackVariant": StackVariant.HIGH_AVAILABILITY.value,
            },
            description="Trigger FIS RDS forced failover on a high-availability Multi-AZ stack and verify reconnect.",
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["database_failover"],
            max_recovery_seconds=180.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind="rds-failover",
            tolerated_ops_inbox_kinds=FAILOVER_TOLERATED_INBOX_KINDS,
            extra_assertions=("database_available", "multi_az_failover_verified"),
        ),
    ),
    CaseSpec(
        case_id="worker_killed_mid_job",
        title="A worker stopped gracefully mid-job hands the job back or ends it cleanly",
        kind=CaseKind.FAILURE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.WORKER_MID_JOB,
            action_id="aws:ecs:stop-task",
            target_scope=TAG_SCOPE,
            parameters={"targetProgressPct": 5},
            description=(
                "Start a durable job, stop its task gracefully and verify a clean end. A worker that dies without a "
                "shutdown, so that its lease has to expire, is not covered."),
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["worker_killed_mid_job"],
            max_recovery_seconds=420.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind=None,
            tolerated_ops_inbox_kinds=JOB_LOSS_TOLERATED_INBOX_KINDS,
            extra_assertions=("no_partial_layer", "job_failure_reported"),
        ),
    ),
    CaseSpec(
        case_id="worker_killed_without_warning",
        title="A worker killed without warning mid-job loses no work",
        kind=CaseKind.FAILURE,
        expectation=Expectation.PASS,
        required_stack_variant=StackVariant.HARD_KILL,
        injection=InjectionSpec(
            kind=InjectionKind.WORKER_MID_JOB,
            action_id=KILL_ACTION,
            target_scope=STANDARD_TAG_SCOPE,
            parameters={"targetProgressPct": 5, "action": {
                "processName": "Honua.Server", "signal": "SIGKILL", "installDependencies": "false"}},
            description=(
                "Start a durable job, kill the server's process without warning and verify that another task finishes "
                "the job. The task carries the agent of AWS FIS, which no customer's task has."),
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["worker_killed_without_warning"],
            max_recovery_seconds=420.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind=None,
            tolerated_ops_inbox_kinds=TASK_KILL_TOLERATED_INBOX_KINDS,
            extra_assertions=("no_partial_layer", "interrupted_jobs_finished", "worker_loss_recorded",
                              "agent_registration_removed"),
        ),
    ),
    CaseSpec(
        case_id="bad_config_push",
        title="Bad config push rolls back automatically",
        kind=CaseKind.FAILURE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.CFN_CHANGE_SET,
            action_id="cloudformation:ExecuteChangeSet",
            target_scope=TAG_SCOPE,
            parameters={"onStackFailure": "ROLLBACK", "changeKind": "bad_config"},
            description="Point the server at a webhook secret that does not exist, so its new tasks cannot start.",
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["bad_config_push"],
            max_recovery_seconds=420.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind="ecs-deployment-failed",
            tolerated_ops_inbox_kinds=("cloudwatch-alarm",),
            extra_assertions=("rollback_completed", "prior_version_restored"),
        ),
    ),
    CaseSpec(
        case_id="bad_image_deploy",
        title="Bad image deploy rolls back automatically",
        kind=CaseKind.FAILURE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.CFN_CHANGE_SET,
            action_id="cloudformation:ExecuteChangeSet",
            target_scope=TAG_SCOPE,
            parameters={"onStackFailure": "ROLLBACK", "changeKind": "bad_image"},
            description="Deploy a failing pinned image URI via CloudFormation change set expecting automatic rollback.",
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["bad_image_deploy"],
            max_recovery_seconds=480.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind="ecs-deployment-failed",
            tolerated_ops_inbox_kinds=BAD_IMAGE_TOLERATED_INBOX_KINDS,
            extra_assertions=("rollback_completed", "prior_version_restored"),
        ),
    ),
    CaseSpec(
        case_id="expired_credential",
        title="Credential rotation and revocation complete within the documented interruption",
        kind=CaseKind.FAILURE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.CREDENTIAL_ROTATION,
            action_id="cloudformation:ExecuteChangeSet",
            target_scope=TAG_SCOPE,
            parameters={"parameterKey": "ApplicationDatabasePasswordGeneration", "revokeProbeKey": True},
            description="Store a new database password, bump its generation via CloudFormation and revoke a probe API key.",
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["expired_credential"],
            max_recovery_seconds=600.0,
            limit_is_provisional=True,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind=None,
            extra_assertions=("rotation_interruption_bounded", "stored_password_replaced", "revoked_key_rejected"),
        ),
    ),
    CaseSpec(
        case_id="bake_time_synthetic_probe",
        title="A release that serves errors is detected and undone in its bake window",
        kind=CaseKind.BAKE_PROBE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.BAKE_TIME_PROBE,
            action_id="cloudformation:ExecuteChangeSet",
            target_scope=TAG_SCOPE,
            parameters={
                "deploymentStrategy": DEFAULT_DEPLOYMENT_STRATEGY,
                "parameterKey": "QualificationFault",
                "parameterValue": "ServeErrors",
            },
            description=(
                "Release a server that passes its health checks and answers every other request with an error. "
                "The installer's update script names the install's 5xx alarms as rollback triggers for the bake window."
            ),
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["bake_time_synthetic_probe"],
            max_recovery_seconds=720.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind="cloudwatch-alarm",
            tolerated_ops_inbox_kinds=("ecs-deployment-failed",),
            extra_assertions=(
                "pre_deploy_alarms_clear",
                "post_rollout_error_injected",
                "synthetic_probe_active",
                "alarm_fired_during_bake",
                "release_rolled_back",
            ),
        ),
    ),
    CaseSpec(
        case_id="upgrade_good_image",
        title="Non-schema good image upgrade completes cleanly",
        kind=CaseKind.UPGRADE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.CFN_CHANGE_SET,
            action_id="cloudformation:ExecuteChangeSet",
            target_scope=TAG_SCOPE,
            parameters={"onStackFailure": "ROLLBACK", "changeKind": "good_image"},
            description="Upgrade the stack to a verified non-schema server image URI.",
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["upgrade_good_image"],
            max_recovery_seconds=720.0,
            limit_is_provisional=True,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind=None,
            extra_assertions=("stayed_available", "target_version_active"),
        ),
    ),
    CaseSpec(
        case_id="upgrade_bad_image",
        title="Non-schema bad image upgrade rolls back automatically",
        kind=CaseKind.UPGRADE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.CFN_CHANGE_SET,
            action_id="cloudformation:ExecuteChangeSet",
            target_scope=TAG_SCOPE,
            parameters={"onStackFailure": "ROLLBACK", "changeKind": "bad_image"},
            description="Attempt a non-schema upgrade to a deliberately failing image URI expecting rollback.",
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["upgrade_bad_image"],
            max_recovery_seconds=480.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind="ecs-deployment-failed",
            tolerated_ops_inbox_kinds=BAD_IMAGE_TOLERATED_INBOX_KINDS,
            extra_assertions=("rollback_completed", "prior_version_restored"),
        ),
    ),
    CaseSpec(
        case_id="upgrade_bad_config",
        title="Non-schema bad config update rolls back automatically",
        kind=CaseKind.UPGRADE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.CFN_CHANGE_SET,
            action_id="cloudformation:ExecuteChangeSet",
            target_scope=TAG_SCOPE,
            parameters={"onStackFailure": "ROLLBACK", "changeKind": "bad_config"},
            description="Update to a webhook secret that does not exist, so the new tasks cannot start.",
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["upgrade_bad_config"],
            max_recovery_seconds=420.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind="ecs-deployment-failed",
            tolerated_ops_inbox_kinds=("cloudwatch-alarm",),
            extra_assertions=("rollback_completed", "prior_version_restored"),
        ),
    ),
    # After the failure cases, because it leaves the watchdog notifying only.
    CaseSpec(
        case_id="upgrade_good_config",
        title="Non-schema good config update completes cleanly",
        kind=CaseKind.UPGRADE,
        expectation=Expectation.PASS,
        injection=InjectionSpec(
            kind=InjectionKind.CFN_CHANGE_SET,
            action_id="cloudformation:ExecuteChangeSet",
            target_scope=TAG_SCOPE,
            parameters={"onStackFailure": "ROLLBACK", "changeKind": "good_config"},
            description="Update a non-schema configuration parameter to a valid value.",
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["upgrade_good_config"],
            max_recovery_seconds=720.0,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind=None,
            extra_assertions=("stayed_available", "target_config_active"),
        ),
    ),
    CaseSpec(
        case_id="mixed_load_rolling_update",
        title="Mixed traffic scales out, completes a rolling update under load, and scales back in",
        kind=CaseKind.UPGRADE,
        expectation=Expectation.PASS,
        required_stack_variant=StackVariant.STANDARD,
        injection=InjectionSpec(
            kind=InjectionKind.CFN_CHANGE_SET,
            action_id="cloudformation:ExecuteChangeSet",
            target_scope=STANDARD_TAG_SCOPE,
            parameters={"onStackFailure": "ROLLBACK", "changeKind": "rolling_load_config",
                        "requiredStackVariant": StackVariant.STANDARD.value, "concurrency": 8,
                        "readsPerWrite": 9, "requestsPerTargetPerMinute": 1200,
                        "scaleInRequestsPerTargetPerMinute": 300, "maxErrorRate": 0.001},
            description=(
                "Drive bounded concurrent read/write traffic to trigger scale-out, execute a rolling update under "
                "load, and wait for scale-in under reduced traffic while verifying error-rate, database-connection, "
                "and recovery bounds."
            ),
        ),
        pass_rule=PassRule(
            cause_evidence=CAUSE_EVIDENCE["mixed_load_rolling_update"],
            max_recovery_seconds=720.0,
            limit_is_provisional=True,
            require_data_probe=True,
            require_zero_operator_action=True,
            expected_ops_inbox_kind=None,
            extra_assertions=("scaled_out_under_load", "rolling_update_under_load", "scaled_in_after_load",
                              "load_error_rate_bounded", "database_connections_healthy"),
        ),
    ),
)

CASES: dict[str, CaseSpec] = {spec.case_id: spec for spec in _CASE_LIST}

HARD_KILL_CASES = tuple(spec.case_id for spec in _CASE_LIST if spec.required_stack_variant is StackVariant.HARD_KILL)
FAILURE_CASES = tuple(spec.case_id for spec in _CASE_LIST
                      if spec.kind is CaseKind.FAILURE and spec.case_id not in HARD_KILL_CASES)
BAKE_PROBE_CASES = tuple(spec.case_id for spec in _CASE_LIST if spec.kind is CaseKind.BAKE_PROBE)
LOAD_CASES = ("mixed_load_rolling_update",)
UPGRADE_CASES = tuple(
    spec.case_id for spec in _CASE_LIST if spec.kind is CaseKind.UPGRADE and spec.case_id not in LOAD_CASES
)
CORE_CASES = (
    "ecs_task_kill",
    "database_failover",
    "worker_killed_mid_job",
    "expired_credential",
    "bake_time_synthetic_probe",
    "upgrade_good_image",
    "upgrade_good_config",
)

CASE_SETS: dict[str, tuple[str, ...]] = {
    "failure": FAILURE_CASES,
    "bake_probe": BAKE_PROBE_CASES,
    "upgrade": UPGRADE_CASES,
    "load": LOAD_CASES,
    "hard-kill": HARD_KILL_CASES,
    "core": CORE_CASES,
    # Every case that a customer's kind of install can run; the hard-kill case needs an install of its own.
    "all": tuple(spec.case_id for spec in _CASE_LIST if spec.case_id not in HARD_KILL_CASES),
}


def get_case(case_id: str) -> CaseSpec:
    if case_id not in CASES:
        raise ValueError(f"Unknown case id: {case_id}")
    return CASES[case_id]


def resolve_cases(case_set: str, custom_csv: str = "") -> tuple[CaseSpec, ...]:
    if case_set == "custom":
        ids = [item.strip() for item in custom_csv.split(",") if item.strip()]
        if not ids:
            raise ValueError("Custom case set must specify at least one case id")
        if len(ids) != len(set(ids)):
            raise ValueError("Custom case set contains duplicate case ids")
        chosen = {get_case(case_id).case_id for case_id in ids}
        return tuple(spec for spec in _CASE_LIST if spec.case_id in chosen)
    if case_set not in CASE_SETS:
        raise ValueError(f"Unknown case set: {case_set}")
    return tuple(CASES[case_id] for case_id in CASE_SETS[case_set])
