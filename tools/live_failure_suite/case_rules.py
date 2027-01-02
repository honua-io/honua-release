"""What the cases of the catalogue share: the tags an experiment may select by, and the inbox entries a fault may cause."""

from __future__ import annotations

from .assertions import titled_kind
from .models import (
    CHAOS_TARGET_TAG_KEY,
    CHAOS_TARGET_TAG_VALUE,
    GATE_TAG_KEY,
    GATE_TAG_VALUE,
    HIGH_AVAILABILITY_VARIANT_TAG_VALUE,
    SELF_CHECK_RULE,
    STACK_VARIANT_TAG_KEY,
    STANDARD_VARIANT_TAG_VALUE,
    WATCHDOG_RECOVERED_TITLE,
    WATCHDOG_RULE,
)

TAG_SCOPE = {GATE_TAG_KEY: GATE_TAG_VALUE, CHAOS_TARGET_TAG_KEY: CHAOS_TARGET_TAG_VALUE}
HA_TAG_SCOPE = {**TAG_SCOPE, STACK_VARIANT_TAG_KEY: HIGH_AVAILABILITY_VARIANT_TAG_VALUE}
STANDARD_TAG_SCOPE = {**TAG_SCOPE, STACK_VARIANT_TAG_KEY: STANDARD_VARIANT_TAG_VALUE}

# One fault of these kinds is one entry: its title may change while the fault runs its course, its id may not.
ONE_ENTRY_PER_FAULT_KINDS = ("ecs-deployment-failed",)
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
