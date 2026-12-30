"""Read-only view of the test install: its own resources, and whether it is healthy."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import re
from typing import Any, Iterator

from .aws_calls import AwsCall, all_pages
from .injectors import InjectionGuardError
from .models import INSTALL_LOGICAL_ID

SETTLED_STACK_STATUSES = frozenset({"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"})
SERVICE_ALARMS = ("OpsAlarmTarget5xx", "OpsAlarmTargetLatency", "OpsAlarmNoHealthyTargets")
EDGE_ALARM = "OpsAlarmEdge5xx"
RELEASE_ERROR_ALARMS = ("OpsAlarmTarget5xx", EDGE_ALARM)
UPDATE_ACCEPTED = "UPDATE_COMPLETE"
ROLLBACK_STARTED = "UPDATE_ROLLBACK_IN_PROGRESS"
FAILOVER_COMPLETED = re.compile(r"failover (completed|to standby complete)")
MAX_DESCRIBED_TASKS = 100
# Without it CloudWatch leaves out composite alarms and does not say so.
EVERY_ALARM_TYPE = ("--alarm-types", "MetricAlarm", "CompositeAlarm")
REQUIRED_RESOURCES = ("Cluster", "Service", "Targets", "Database", "ApplicationDatabaseCredentials", *SERVICE_ALARMS)


@dataclass(frozen=True)
class Installation:
    """Physical ids of the one install a run may touch, read from its own CloudFormation stacks."""

    stack_id: str
    install_id: str
    origin: str
    resources: dict[str, str]

    def alarm_names(self, logical_ids: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(self.resources[name] for name in logical_ids if name in self.resources)

    @property
    def cluster_name(self) -> str:
        return self.resources["Cluster"].rsplit("/", 1)[-1]

    @property
    def service_name(self) -> str:
        return self.resources["Service"].rsplit("/", 1)[-1]


def stack_resources(aws: AwsCall, stack_id: str) -> dict[str, str]:
    command = ("cloudformation", "list-stack-resources", "--stack-name", stack_id)
    return {
        item["LogicalResourceId"]: item["PhysicalResourceId"]
        for item in all_pages(aws, command, "StackResourceSummaries")
        if item.get("PhysicalResourceId")
    }


def stack_outputs(stack: dict[str, Any]) -> dict[str, str]:
    return {item["OutputKey"]: item["OutputValue"] for item in stack.get("Outputs") or []}


def discover_installation(aws: AwsCall, stack: dict[str, Any]) -> Installation:
    install_id = stack_resources(aws, stack["StackId"]).get(INSTALL_LOGICAL_ID, "")
    if not install_id:
        raise InjectionGuardError(f"the test stack has no {INSTALL_LOGICAL_ID} resource")
    resources = stack_resources(aws, install_id)
    missing = [name for name in REQUIRED_RESOURCES if name not in resources]
    if missing:
        raise InjectionGuardError(f"the install lacks {', '.join(missing)}")
    origin = stack_outputs(stack).get("HonuaUrl", "").rstrip("/")
    if not origin.startswith("https://"):
        raise InjectionGuardError("the test stack exposes no https HonuaUrl")
    return Installation(stack["StackId"], install_id, origin, resources)


def stopped_tasks(aws: AwsCall, cluster: str) -> list[dict[str, Any]]:
    """The tasks ECS has stopped or is stopping. It forgets each about an hour later."""
    arns = aws("ecs", "list-tasks", "--cluster", cluster, "--desired-status", "STOPPED").get("taskArns") or []
    parts = [arns[start:start + MAX_DESCRIBED_TASKS] for start in range(0, len(arns), MAX_DESCRIBED_TASKS)]
    return [task for part in parts
            for task in aws("ecs", "describe-tasks", "--cluster", cluster, "--tasks", *part).get("tasks") or []]


def stop_fact(task: dict[str, Any]) -> dict[str, Any]:
    """Why a task stopped, in the words of ECS for the task and for each of its containers."""
    reasons = [task.get("stoppedReason")]
    for container in task.get("containers") or []:
        reasons.append(container.get("reason"))
        if container.get("exitCode"):
            reasons.append(f"{container['name']} ended with exit code {container['exitCode']}")
    return {"at": task.get("stoppingAt") or task.get("stoppedAt") or task["createdAt"], "kind": "stopped-task",
            "task": task["taskArn"], "stopCode": task.get("stopCode", ""), "reason": "; ".join(filter(None, reasons)),
            "images": [container.get("image", "") for container in task.get("containers") or []]}


class GateStack:
    def __init__(self, aws: AwsCall, installation: Installation) -> None:
        self._aws = aws
        self.installation = installation

    def stack_status(self) -> str:
        return self._describe(self.installation.stack_id)["StackStatus"]

    def last_updated(self) -> str:
        return str(self._describe(self.installation.stack_id).get("LastUpdatedTime", ""))

    def description(self) -> dict[str, Any]:
        return self._describe(self.installation.stack_id)

    def parameters(self) -> tuple[dict[str, Any], ...]:
        return tuple(self.description().get("Parameters") or [])

    def service(self) -> dict[str, Any]:
        installed = self.installation.resources
        services = self._aws(
            "ecs", "describe-services", "--cluster", installed["Cluster"], "--services", installed["Service"],
        ).get("services") or []
        if len(services) != 1:
            raise RuntimeError("cannot read the install's ECS service")
        return services[0]

    def tasks(self) -> list[dict[str, Any]]:
        installed = self.installation.resources
        arns = self._aws(
            "ecs", "list-tasks", "--cluster", installed["Cluster"], "--service-name", self.installation.service_name,
            "--desired-status", "RUNNING",
        ).get("taskArns") or []
        if not arns:
            return []
        return self._aws("ecs", "describe-tasks", "--cluster", installed["Cluster"], "--tasks", *arns).get("tasks") or []

    def running_task_arns(self) -> set[str]:
        return {task["taskArn"] for task in self.tasks() if task.get("lastStatus") == "RUNNING"}

    def task(self, task_arn: str) -> dict[str, Any]:
        """A task as ECS describes it, also for some time after its end; empty when ECS does not know it."""
        found = self._aws("ecs", "describe-tasks", "--cluster", self.installation.resources["Cluster"],
                          "--tasks", task_arn).get("tasks") or [{}]
        return found[0]

    def stop_times(self, task_arn: str) -> tuple[Any, Any]:
        """When ECS began to stop the task and when it had stopped; None for a time that ECS does not report."""
        task = self.task(task_arn)
        return task.get("stoppingAt"), task.get("stoppedAt")

    def task_facts(self) -> list[dict[str, Any]]:
        """Every task the cluster still knows, by its start and its stop, and the service's own events."""
        stopped = stopped_tasks(self._aws, self.installation.resources["Cluster"])
        started = [{"at": task["createdAt"], "kind": "started-task", "task": task["taskArn"]}
                   for task in (*self.tasks(), *stopped) if task.get("createdAt")]
        events = [{"at": item["createdAt"], "kind": "service-event", "reason": item["message"]}
                  for item in self.service().get("events") or []]
        return started + events + [stop_fact(task) for task in stopped]

    def database(self) -> dict[str, Any]:
        instances = self._aws(
            "rds", "describe-db-instances", "--db-instance-identifier", self.installation.resources["Database"],
        ).get("DBInstances") or []
        if len(instances) != 1:
            raise RuntimeError("cannot read the install's database")
        return instances[0]

    def alarm_states(self, names: tuple[str, ...]) -> dict[str, str]:
        alarms = self._aws("cloudwatch", "describe-alarms", "--alarm-names", *names).get("MetricAlarms") or []
        states = {alarm["AlarmName"]: alarm["StateValue"] for alarm in alarms}
        return {name: states.get(name, "MISSING") for name in names}

    def alarm_times(self, name: str, since: str) -> list[str]:
        """When the metric alarm entered ALARM since the given moment."""
        command = ("cloudwatch", "describe-alarm-history", "--alarm-name", name,
                   "--history-item-type", "StateUpdate", "--start-date", since)
        items = all_pages(self._aws, command, "AlarmHistoryItems")
        return sorted(item["Timestamp"] for item in items if str(item.get("HistorySummary", "")).endswith("to ALARM"))

    def alarm_ids(self) -> dict[str, str]:
        """The logical id of each of the install's alarms, by the alarm's name."""
        return {name: logical_id for logical_id, name in self.installation.resources.items() if "Alarm" in logical_id}

    def active_alarms(self) -> frozenset[str]:
        """The logical id of each of the install's alarms that is in ALARM now."""
        ids = self.alarm_ids()
        found = self._aws("cloudwatch", "describe-alarms", *EVERY_ALARM_TYPE, "--alarm-names", *ids)
        return frozenset(ids[alarm["AlarmName"]] for kind in ("MetricAlarms", "CompositeAlarms")
                         for alarm in found.get(kind) or [] if alarm["StateValue"] == "ALARM")

    def fired_alarms(self, since: str) -> list[dict[str, Any]]:
        """Every time one of the install's metric alarms entered ALARM, and the composite alarms still in ALARM: AWS
        shows a composite alarm's history only to a role that may read every alarm of the account."""
        ids = self.alarm_ids()
        found = self._aws("cloudwatch", "describe-alarms", *EVERY_ALARM_TYPE, "--alarm-names", *ids)
        metric, composite = (
            [alarm for alarm in found.get(kind) or [] if as_utc(alarm["StateTransitionedTimestamp"]) >= as_utc(since)]
            for kind in ("MetricAlarms", "CompositeAlarms"))
        fired = [(alarm["AlarmName"], at) for alarm in metric for at in self.alarm_times(alarm["AlarmName"], since)]
        fired += [(alarm["AlarmName"], alarm["StateTransitionedTimestamp"])
                  for alarm in composite if alarm["StateValue"] == "ALARM"]
        return [{"at": at, "alarm": name, "logicalId": ids[name]} for name, at in fired]

    def released_deployments(self, since: str) -> list[dict[str, Any]]:
        """ECS deployments started since the given moment, each with the task definition it released."""
        installed = self.installation.resources
        listed = self._aws(
            "ecs", "list-service-deployments", "--cluster", installed["Cluster"], "--service", installed["Service"],
            "--created-at", f"after={since}",
        ).get("serviceDeployments") or []
        if not listed:
            return []
        arns = [item["serviceDeploymentArn"] for item in listed]
        details = self._aws(
            "ecs", "describe-service-deployments", "--service-deployment-arns", *arns)["serviceDeployments"]
        revisions = sorted({item["targetServiceRevision"]["arn"] for item in details})
        described = self._aws("ecs", "describe-service-revisions", "--service-revision-arns", *revisions)
        tasks = {item["serviceRevisionArn"]: item["taskDefinition"] for item in described["serviceRevisions"]}
        return [{**item, "taskDefinition": tasks[item["targetServiceRevision"]["arn"]]} for item in details]

    def completed_failovers(self, since: str) -> list[str]:
        """RDS documents its events, not the reported zone, as the evidence that a failover ended."""
        events = self._aws(
            "rds", "describe-events", "--source-type", "db-instance",
            "--source-identifier", self.installation.resources["Database"],
            "--event-categories", "failover", "--start-time", since).get("Events") or []
        return [item["Message"] for item in events
                if as_utc(item["Date"]) >= as_utc(since) and FAILOVER_COMPLETED.search(item["Message"])]

    def stack_events(self, stack_id: str, since: str) -> list[dict[str, Any]]:
        """What CloudFormation did in one stack since the given moment, newest first."""
        events = self._aws("cloudformation", "describe-stack-events", "--stack-name", stack_id).get("StackEvents") or []
        return [item for item in events if as_utc(item["Timestamp"]) >= as_utc(since)]

    def event_facts(self, since: str) -> list[dict[str, Any]]:
        return [{"at": item["Timestamp"], "stack": item["StackName"], "resource": item["LogicalResourceId"],
                 "status": item["ResourceStatus"], "reason": item.get("ResourceStatusReason", "")}
                for stack_id in (self.installation.stack_id, self.installation.install_id)
                for item in self.stack_events(stack_id, since)]

    def update_completed_at(self, since: str) -> dt.datetime | None:
        """When the stack first counted as updated, which is before CloudFormation removes the old resources."""
        accepted = [as_utc(item["Timestamp"]) for item in self.stack_events(self.installation.stack_id, since)
                    if item.get("PhysicalResourceId") == self.installation.stack_id
                    and item["ResourceStatus"].startswith(UPDATE_ACCEPTED)]
        return min(accepted, default=None)

    def rollback_reason(self, since: str) -> str:
        """Why CloudFormation started to roll the stack back, in its own words."""
        reasons = [item.get("ResourceStatusReason", "") for item in self.stack_events(self.installation.stack_id, since)
                   if item.get("ResourceStatus") == ROLLBACK_STARTED]
        return reasons[-1] if reasons else "no reason recorded"

    def guarded_alarms(self) -> tuple[str, ...]:
        return self.installation.alarm_names((*SERVICE_ALARMS, EDGE_ALARM))

    def health_problems(self) -> list[str]:
        """Every reason the install is not healthy and settled; empty when it is."""
        return list(self.each_health_problem())

    def each_health_problem(self) -> Iterator[str]:
        """Each one before the next read, so that a read that fails takes none away."""
        yield from self._stack_problems()
        yield from self._service_problems()
        status = self.database().get("DBInstanceStatus")
        if status != "available":
            yield f"database is {status}"

    def alarm_problems(self) -> list[str]:
        states = self.alarm_states(self.guarded_alarms())
        return [f"alarm {name.rsplit('-ops-', 1)[-1]} is {state}" for name, state in states.items() if state != "OK"]

    def _stack_problems(self) -> Iterator[str]:
        reads = {"test stack": self.stack_status,
                 "install stack": lambda: self._describe(self.installation.install_id)["StackStatus"]}
        for name, read in reads.items():
            if (status := read()) not in SETTLED_STACK_STATUSES:
                yield f"{name} is {status}"

    def _service_problems(self) -> Iterator[str]:
        service = self.service()
        desired, running = service.get("desiredCount", 0), service.get("runningCount", 0)
        if desired < 1 or running != desired:
            yield f"service runs {running} of {desired} tasks"
        rollouts = [item.get("rolloutState") for item in service.get("deployments") or []]
        if rollouts != ["COMPLETED"]:
            yield f"service deployments are {rollouts}"
        healthy = len(self.healthy_targets())
        if healthy < max(desired, 1):
            yield f"load balancer sees {healthy} healthy of {desired} tasks"

    def healthy_targets(self) -> list[str]:
        """The address of every task the load balancer finds healthy."""
        targets = self._aws(
            "elbv2", "describe-target-health", "--target-group-arn", self.installation.resources["Targets"],
        ).get("TargetHealthDescriptions") or []
        return [str((item.get("Target") or {}).get("Id")) for item in targets
                if item.get("TargetHealth", {}).get("State") == "healthy"]

    def _describe(self, stack_id: str) -> dict[str, Any]:
        stacks = self._aws("cloudformation", "describe-stacks", "--stack-name", stack_id).get("Stacks") or []
        if len(stacks) != 1:
            raise RuntimeError("cannot read the test stack")
        return stacks[0]


def as_utc(value: str | float) -> dt.datetime:
    """AWS CLI timestamps arrive as ISO text or as epoch seconds, depending on the service."""
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value, dt.timezone.utc)
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
