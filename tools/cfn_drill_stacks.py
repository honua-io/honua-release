"""The stacks of one drill: an install, the copy restored from its snapshot, and the documented steps between them."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import json
import subprocess
from typing import Any

from gate_restored_databases import RESTORES_DATABASE_TAG, remove_restored_copy, restore_names
from gate_stack_protection import require_disposable_gate_stack
from gate_stacks import live_gate_stack_names
from launch_stack_aws import STACK_CAPABILITIES, update_tags
from launch_stack_observations import require
from launch_stack_profile import ELASTICACHE_PREFIX
from live_failure_stack import (
    Journal,
    StackRequest,
    attempt,
    build_disposable_template,
    confirm_deletion,
    create,
    find_stack,
    leftovers,
    log_group_problems,
    owner_tags,
    request_deletion,
    require_no_other_install,
    sign_in_parameters,
)
from live_failure_suite.aws_calls import all_pages
from live_failure_suite.gate_stack import as_utc, stack_outputs, stack_resources
from live_failure_suite.waiting import Clock, Deadline
from native_ecs_attempt import RetryableStackRead
from reap_gate_stacks import database_instances
from restore_steps import INVALIDATION_SERVICE, steps_parameters, write_steps_template
from round_receipts import deployed_template_sha256
from runs_itself_install import InstallConfig, failure_reasons, publish_bound_template, validate_config

SERVER_CONTAINER = "honua"
ARCHITECTURE_ATTRIBUTE = "ecs.cpu-architecture"
SERVICE_LIMIT_SECONDS = 15 * 60
UPDATE_LIMIT_SECONDS = 50 * 60
MAINTENANCE_TASKS = {"MinTasks": "0", "MaxTasks": "1"}
CANDIDATE_TEMPLATE_SUFFIX = "-candidate"
SERVING_TASKS = {"MinTasks": "-1", "MaxTasks": "-1"}


@dataclass(frozen=True)
class Drill:
    """One run: its settings, its cloud account, what it has recorded so far, and its clock."""

    config: InstallConfig
    aws: Any
    journal: Journal
    clock: Clock

    @property
    def names(self) -> dict[str, str]:
        return stack_names(self.config.run_id)

    def name(self, role: str) -> str:
        return self.names[role]

    def facts(self, role: str) -> dict[str, Any]:
        return self.journal.stacks.get(role, {})

    def stack(self, role: str) -> dict[str, Any]:
        require(bool(self.facts(role).get("id")), f"the {role} stack was not created")
        return self.aws("cloudformation", "describe-stacks", "--stack-name", self.facts(role)["id"])["Stacks"][0]

    def resources(self, role: str) -> dict[str, str]:
        return stack_resources(self.aws, self.facts(role)["id"])

    def wait(self, reached: Callable[[], bool], limit: tuple[float, str]) -> None:
        Deadline.after(self.clock, limit[0]).wait_until(reached, limit)


def stack_names(run_id: str) -> dict[str, str]:
    """In the order they are deleted: each stack uses resources of the ones after it."""
    source = f"honua-gate-{run_id}-src"
    restored = f"honua-gate-{run_id}-rec"
    return {"steps": f"{restored}-steps", "restored": restored, "source": source}


def install_request(drill: Drill, role: str, parameters: dict[str, str]) -> StackRequest:
    """The customer's template with its defaults, except what a throwaway install in the gate account needs."""
    config = drill.config
    defaults = {
        "NamePrefix": "honua-gate", "Size": "Small", "Availability": "Standard", "CpuArchitecture": "ARM64",
        "Protection": "Contain", "WatchdogMode": "NotifyOnly", "DeletionProtection": "false",
        "BackupRetentionDays": "0", "AdminEmail": config.admin_email, "OpsNotificationEmail": config.admin_email,
        "ServerImageUri": config.image}
    return StackRequest(drill.name(role), config.template_url, config.cfn_role_arn, {**defaults, **parameters}, {
        **owner_tags(config), "honua:qualification": "true", "honua:stack-role": "ephemeral-test",
        "honua:lifecycle": "ephemeral", RESTORES_DATABASE_TAG: "true"})


def create_install(drill: Drill, role: str, parameters: dict[str, str]) -> None:
    stack = create(drill.aws, install_request(drill, role, parameters),
                   lambda **facts: drill.journal.record(role, **facts))
    origin = stack_outputs(stack).get("HonuaUrl", "").rstrip("/")
    require(origin.startswith("https://"), f"the {role} stack exposes no https HonuaUrl")
    types = {item["ResourceType"] for item in all_pages(
        drill.aws, ("cloudformation", "list-stack-resources", "--stack-name", stack["StackId"]), "StackResourceSummaries")}
    drill.journal.record(role, url=origin, redis=any(name.startswith(ELASTICACHE_PREFIX) for name in types))


def create_source(drill: Drill, environ: dict[str, str]) -> None:
    validate_config(drill.config)
    drill.config.journal_dir.mkdir(parents=True, exist_ok=True)
    require_no_other_install(drill.aws)
    publish_release_template(drill.config)
    drill.journal.record("source", installerSha=checked_out_commit(drill.config))
    create_install(drill, "source", sign_in_parameters(environ))


def publish_release_template(config: InstallConfig) -> None:
    publish_bound_template(config, build_disposable_template(config))


def checked_out_commit(config: InstallConfig) -> str:
    return subprocess.run(["git", "-C", str(config.harness_dir), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()


def candidate_release(config: InstallConfig) -> InstallConfig:
    """The same run's settings with a template address of its own, so that both releases stay published."""
    return replace(config, template_suffix=CANDIDATE_TEMPLATE_SUFFIX)


def running_template(drill: Drill, role: str) -> str:
    return deployed_template_sha256(drill.aws(
        "cloudformation", "get-template", "--stack-name", drill.facts(role)["id"], "--template-stage", "Original"))


def snapshot_source(drill: Drill) -> None:
    database = drill.resources("source")["Database"]
    snapshot = restore_names(database, drill.name("source")).snapshot_id
    drill.aws("rds", "create-db-snapshot", "--db-instance-identifier", database, "--db-snapshot-identifier", snapshot)
    drill.aws("rds", "wait", "db-snapshot-available", "--db-snapshot-identifier", snapshot)
    drill.journal.record("snapshot", name=snapshot)


def create_restored(drill: Drill, environ: dict[str, str]) -> None:
    """Restore as a customer does: a new stack from the snapshot and the earlier stack's keys and secrets, kept closed."""
    outputs = stack_outputs(drill.stack("source"))
    snapshot = drill.facts("snapshot")["name"]
    drill.journal.record("recovery", requestedAt=drill.clock.moment().utc)
    create_install(drill, "restored", {
        **sign_in_parameters(environ), **MAINTENANCE_TASKS, "RestoreSnapshotIdentifier": snapshot,
        "RestoreSecretArns": outputs["RestoreSecretArns"], "WrappingKmsKeyArns": outputs["WrappingKmsKeyArns"]})
    given = {item["ParameterKey"]: item["ParameterValue"] for item in drill.stack("restored")["Parameters"]}
    drill.journal.record(
        "recovery", databaseSeconds=database_restore_seconds(drill),
        restoredInstance=drill.resources("restored")["Database"],
        fromSnapshot=given.get("RestoreSnapshotIdentifier") == snapshot)


def database_restore_seconds(drill: Drill) -> float:
    """How long CloudFormation took from asking for the restored database to its being ready."""
    command = ("cloudformation", "describe-stack-events", "--stack-name", drill.facts("restored")["id"])
    times = {event["ResourceStatus"]: as_utc(event["Timestamp"])
             for event in all_pages(drill.aws, command, "StackEvents") if event["LogicalResourceId"] == "Database"}
    require({"CREATE_IN_PROGRESS", "CREATE_COMPLETE"} <= times.keys(), "the restored database has no creation events")
    return (times["CREATE_COMPLETE"] - times["CREATE_IN_PROGRESS"]).total_seconds()


def run_restore_steps(drill: Drill) -> None:
    """Do what the restore guide asks before the restored server opens: end old credentials and bring the files over."""
    drill.wait(lambda: has_stopped(drill, "restored"), (SERVICE_LIMIT_SECONDS, "the restored server to stop"))
    template = write_steps_template(drill.config.journal_dir)
    database = drill.aws("rds", "describe-db-instances", "--db-instance-identifier",
                         drill.facts("recovery")["restoredInstance"])["DBInstances"][0]
    sources = {role: {**drill.resources(role), **stack_outputs(drill.stack(role))} for role in ("source", "restored")}
    parameters = steps_parameters(sources, database["Endpoint"]["Address"], drill.config.account)
    stack = create(drill.aws, StackRequest(
        drill.name("steps"), template, drill.config.cfn_role_arn, parameters,
        {**owner_tags(drill.config), "honua:stack-role": "ephemeral-test"}),
        lambda **facts: drill.journal.record("steps", **facts))
    drill.journal.record("steps", filesCopied=int(stack_outputs(stack)["FilesCopied"]),
                         credentialsInvalidated=invalidation_is_healthy(drill))


def invalidation_is_healthy(drill: Drill) -> bool:
    """The container reports healthy only after a new connection counted no remaining credential."""
    cluster = drill.resources("restored")["Cluster"]
    tasks = tasks_of(drill.aws, (cluster, drill.resources("steps")[INVALIDATION_SERVICE]))
    return bool(tasks) and all(task.get("healthStatus") == "HEALTHY" for task in tasks)


def tasks_of(aws: Any, service: tuple[str, str], desired: str = "RUNNING") -> list[dict[str, Any]]:
    cluster, name = service
    listed = aws("ecs", "list-tasks", "--cluster", cluster, "--service-name", name.rsplit("/", 1)[-1],
                 "--desired-status", desired).get("taskArns") or []
    return aws("ecs", "describe-tasks", "--cluster", cluster, "--tasks", *listed)["tasks"] if listed else []


def server_service(drill: Drill, role: str) -> tuple[str, str]:
    resources = drill.resources(role)
    return resources["Cluster"], resources["Service"]


def has_stopped(drill: Drill, role: str) -> bool:
    """No task runs or is still ending; one that is asked to stop goes on working until it has."""
    service = server_service(drill, role)
    if tasks_of(drill.aws, service):
        return False
    # Listed second: a task asked to stop between the two lists is then still seen.
    return all(task["lastStatus"] == "STOPPED" for task in tasks_of(drill.aws, service, "STOPPED"))


def carried_parameters(drill: Drill, stack: dict[str, Any], template_url: str) -> dict[str, Any]:
    """The stack's parameters that the template still declares; CloudFormation refuses to carry over any other."""
    summary = drill.aws("cloudformation", "get-template-summary", "--template-url", template_url)
    declared = {item["ParameterKey"] for item in summary["Parameters"]}
    return {"Parameters": [item for item in stack.get("Parameters") or [] if item["ParameterKey"] in declared]}


def updated_parameters(stack: dict[str, Any], changes: dict[str, str]) -> str:
    kept = [{"ParameterKey": item["ParameterKey"], "UsePreviousValue": True}
            for item in stack.get("Parameters") or [] if item["ParameterKey"] not in changes]
    return json.dumps(kept + [{"ParameterKey": key, "ParameterValue": value} for key, value in changes.items()])


def open_restored(drill: Drill) -> None:
    update = StackUpdate(drill, "restored")
    require_disposable_gate_stack(update.before)
    drill.aws("cloudformation", "update-stack", "--stack-name", update.before["StackId"], "--use-previous-template",
              "--capabilities", *STACK_CAPABILITIES, "--tags", *update_tags(update.before),
              "--parameters", updated_parameters(update.before, SERVING_TASKS))
    update.follow()
    drill.wait(lambda: bool(tasks_of(drill.aws, server_service(drill, "restored"))), (SERVICE_LIMIT_SECONDS, "the restored server to start"))


@dataclass
class StackUpdate:
    """One update, followed from the state the stack had before it: an earlier update's end is never taken for its own."""

    drill: Drill
    role: str

    def __post_init__(self) -> None:
        self.before = self.drill.stack(self.role)
        self._latest = self.before

    def follow(self, observe: Callable[[], None] = lambda: None) -> None:
        def ended() -> bool:
            observe()
            try:
                self._latest = self.drill.stack(self.role)
            except RetryableStackRead:
                return False
            return (self._latest.get("LastUpdatedTime") != self.before.get("LastUpdatedTime")
                    and not self._latest["StackStatus"].endswith("_IN_PROGRESS"))

        self.drill.wait(ended, (UPDATE_LIMIT_SECONDS, f"the {self.role} stack update"))
        status = self._latest["StackStatus"]
        require(status == "UPDATE_COMPLETE",
                f"the {self.role} stack update ended {status}: {failure_reasons(self.drill.aws, self.before['StackId'])}")


def running_server(drill: Drill, role: str) -> tuple[str, str]:
    """The one image digest and processor architecture that the running tasks report."""
    seen = set()
    for task in tasks_of(drill.aws, server_service(drill, role)):
        images = [item.get("imageDigest", "") for item in task["containers"] if item["name"] == SERVER_CONTAINER]
        architectures = [item["value"] for item in task.get("attributes") or [] if item["name"] == ARCHITECTURE_ATTRIBUTE]
        seen.add((*images, *architectures))
    require(len(seen) == 1 and len(next(iter(seen))) == 2, f"the {role} tasks do not all report one image: {sorted(seen)}")
    digest, architecture = seen.pop()
    return digest, architecture.upper()


def remove_snapshot(drill: Drill, facts: dict[str, Any]) -> list[str]:
    return [problem for database in database_instances(drill.aws, facts["id"])
            for problem in remove_restored_copy(drill.aws, restore_names(database, facts["name"]))]


def tear_down(drill: Drill, role: str) -> list[str]:
    """Delete one of the run's stacks and return everything that is left of it, in words."""
    facts = {**drill.facts(role), "name": drill.name(role)}
    problems = attempt(facts, lambda: stacks_that_use(drill, role)) or attempt(facts, lambda: find_stack(drill.aws, facts))
    if not problems and facts.get("id"):
        problems = attempt(facts, lambda: request_deletion(drill.config, drill.aws, facts))
    return problems + (finish_deletion(drill, facts) if facts.get("own") else [])


def stacks_that_use(drill: Drill, role: str) -> list[str]:
    """The restored stack runs on the source's keys, and the steps run in its network, so each goes before the next."""
    live = live_gate_stack_names(drill.aws)
    earlier = list(drill.names.values())[:list(drill.names).index(role)]
    return [f"{drill.name(role)} is kept: {name} still uses it" for name in earlier if name in live]


def finish_deletion(drill: Drill, facts: dict[str, Any]) -> list[str]:
    checks = (lambda: remove_snapshot(drill, facts),
              lambda: confirm_deletion(drill.config, drill.aws, facts["id"]),
              lambda: leftovers(drill.aws, facts),
              lambda: log_group_problems(drill.aws, facts["name"]))
    return [problem for check in checks for problem in attempt(facts, check)]
