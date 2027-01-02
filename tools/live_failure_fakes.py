"""An install that exists only in memory, answering in the shapes AWS and the service answer in."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
from itertools import takewhile
import json
import threading
from typing import Any, Callable

from launch_stack_aws import AwsCommandError
from tools.live_failure_suite.fault_agent import VARIANT_TAG
from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.waiting import Clock

RUN_ID = "41234567890"
STACK_NAME = f"honua-gate-{RUN_ID}"
ACCOUNT = "000000000000"
REGION = "us-east-1"
STACK_ID = f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/{STACK_NAME}/11111111-aaaa"
INSTALL_NAME = f"{STACK_NAME}-LaunchStack-A1B2C3D4E5F6"
INSTALL_ID = f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/{INSTALL_NAME}/22222222-bbbb"
ORIGIN = "https://gate.example.invalid"
CLUSTER = f"{INSTALL_NAME}-Cluster-C1"
SERVICE_ARN = f"arn:aws:ecs:us-east-1:{ACCOUNT}:service/{CLUSTER}/server"
DATABASE = f"{STACK_NAME}-db"
DATABASE_ARN = f"arn:aws:rds:us-east-1:{ACCOUNT}:db:{DATABASE}"
STORAGE_BUCKET = f"{STACK_NAME}-storage"
TASK_ROLE_NAME = f"{STACK_NAME}-task-role"
TASK_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{TASK_ROLE_NAME}"
LOG_GROUP = f"/honua/{STACK_NAME}"
STOP_ALARM = f"{STACK_NAME}-fis-runaway-stop"
GOOD_IMAGE = "registry.example.invalid/honua@sha256:" + "a" * 64
BAD_IMAGE = "registry.example.invalid/honua@sha256:" + "b" * 64
FIRST_IMAGE = "registry.example.invalid/honua@sha256:" + "0" * 64
ALARMS = {f"OpsAlarm{name}": f"{INSTALL_NAME}-ops-{name}"
          for name in ("Target5xx", "TargetLatency", "NoHealthyTargets", "Edge5xx", "SiteDown", "DatabaseConnections",
                       "DatabaseStorage")}
COMPOSITE_ALARMS = {ALARMS["OpsAlarmSiteDown"]}
INSTALL_RESOURCES = {
    "Cluster": CLUSTER, "Service": SERVICE_ARN, "Database": DATABASE,
    "Targets": f"arn:aws:elasticloadbalancing:us-east-1:{ACCOUNT}:targetgroup/t/1",
    "ApplicationDatabaseCredentials": f"arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:ApplicationDatabaseCredenti-a1B2c3D4e5F6-g7H8i9",
    "FilesBucket": STORAGE_BUCKET,
    "TaskRole": TASK_ROLE_NAME,
    "ApplicationLogs": LOG_GROUP, **ALARMS,
}
START = dt.datetime(2026, 12, 22, tzinfo=dt.timezone.utc)
LONG_AGO = (START - dt.timedelta(days=1)).isoformat()
CALL_SECONDS = 0.01
ZONE_REPORT_LAG_SECONDS = 300
RELEASE_SECONDS = 30
# AWS takes this long to resolve an experiment's targets, and then to run its action.
EXPERIMENT_START_SECONDS = 20
EXPERIMENT_ACTION_SECONDS = 7
TASK_REPLACEMENT_SECONDS = 60
# A stopped task goes on with the work it has for this long: it leaves the load balancer, then ECS asks it to stop and
# at last kills it.
SHUTDOWN_SECONDS = 30 + 120
# An old task loses new database connections once a new task has changed the password.
PASSWORD_CHANGE_SECONDS = 20
SCALE_OUT_DELAY_SECONDS = 15
SCALE_IN_DELAY_SECONDS = 20
SCALE_WINDOW_SECONDS = 60.0
SCALE_OUT_REQUESTS_PER_TASK = 600
SCALE_OUT_PERIODS = 3
SCALE_IN_REQUESTS_PER_TASK = 540
SCALE_IN_PERIODS = 15
TIMELINE_STEP_SECONDS = 1.0
WATCHDOG_RULE = "watchdog-incident"
MISSING_SECRET_REASON = (
    "ResourceInitializationError: unable to pull secrets or registry auth: unable to retrieve secret from asm: "
    "ResourceNotFoundException: Secrets Manager can't find the specified secret")
IMAGE_PULL_REASON = "CannotPullContainerError: pull image manifest has been retried 1 time(s): not found"
DATABASE_UNAVAILABLE = {"@l": "Warning", "@mt": "Database unavailable for {RequestPath} [{CorrelationId}]",
                        "EventId": {"Id": 5021}}


def task_arn(number: int) -> str:
    return f"arn:aws:ecs:us-east-1:{ACCOUNT}:task/{CLUSTER}/{number:032x}"


def alarm_arn(name: str) -> str:
    return f"arn:aws:cloudwatch:us-east-1:{ACCOUNT}:alarm:{name}"


def alarm_type(name: str) -> str:
    return "CompositeAlarm" if name in COMPOSITE_ALARMS else "MetricAlarm"


def values_of(option: str, args: list[str]) -> list[str]:
    """Every value that follows the option, up to the next option."""
    values = args[args.index(option) + 1:] if option in args else []
    return list(takewhile(lambda value: not value.startswith("--"), values))


def asked_alarm_types(args: list[str]) -> list[str]:
    """CloudWatch answers with metric alarms only, unless the call names the types it wants."""
    return values_of("--alarm-types", args) or ["MetricAlarm"]


class Timeline:
    """Virtual time: sleeping runs whatever was scheduled to happen meanwhile."""

    def __init__(self) -> None:
        self.now = 0.0
        self._events: list[tuple[float, Callable[[], None]]] = []
        self._lock = threading.RLock()
        self._listeners: list[Callable[[], None]] = []
        self._notifying = False

    @property
    def has_listeners(self) -> bool:
        with self._lock:
            return bool(self._listeners)

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    def after(self, seconds: float, event: Callable[[], None]) -> None:
        with self._lock:
            self._events.append((self.now + seconds, event))

    def advance(self, seconds: float) -> None:
        if seconds >= TIMELINE_STEP_SECONDS and self._should_step():
            remaining = seconds
            while remaining > 0:
                step = min(remaining, TIMELINE_STEP_SECONDS)
                self._advance_once(step)
                self._notify_listeners()
                remaining -= step
            return
        self._advance_once(seconds)

    def _should_step(self) -> bool:
        with self._lock:
            return bool(self._listeners) and not self._notifying

    def _advance_once(self, seconds: float) -> None:
        with self._lock:
            target = self.now + seconds
            while due := sorted((item for item in self._events if item[0] <= target), key=lambda item: item[0]):
                self._events.remove(due[0])
                self.now = max(self.now, due[0][0])
                due[0][1]()
            self.now = target

    def _notify_listeners(self) -> None:
        with self._lock:
            if self._notifying or not self._listeners:
                return
            self._notifying = True
            listeners = tuple(self._listeners)
        try:
            for listener in listeners:
                listener()
        finally:
            with self._lock:
                self._notifying = False

    def utc(self) -> dt.datetime:
        return START + dt.timedelta(seconds=self.now)

    def clock(self) -> Clock:
        return Clock(monotonic=lambda: self.now, sleep=self.advance, utc_now=self.utc, subscribe=self.subscribe)


@dataclass
class World:
    """The install's state. A test bends one behaviour and leaves the rest working."""

    variant: StackVariant = StackVariant.STANDARD
    time: Timeline = field(default_factory=Timeline)
    status: str = "CREATE_COMPLETE"
    updated: str = ""
    parameters: dict[str, str] = field(default_factory=dict)
    release: int = 1
    image: str = FIRST_IMAGE
    zones: tuple[str, str] = ("us-east-1a", "us-east-1b")
    alarms: dict[str, str] = field(default_factory=dict)
    alarm_history: dict[str, list[str]] = field(default_factory=dict)
    deployments: list[dict[str, Any]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    rollback: dict[str, Any] = field(default_factory=dict)
    experiment: dict[str, Any] = field(default_factory=dict)
    stopped_tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    created: dict[str, str] = field(default_factory=dict)
    log: list[dict[str, Any]] = field(default_factory=list)
    extra_stack_tags: dict[str, str] = field(default_factory=dict)
    work_ends: dict[str, float] = field(default_factory=dict)
    database_events: list[dict[str, Any]] = field(default_factory=list)
    stack_events: list[dict[str, Any]] = field(default_factory=list)
    failover_event_lag_seconds: float = 0.0
    alarm_title: str = "A cloudwatch-alarm finding"
    database_password: str = ""
    bucket_policy: dict[str, Any] | None = None
    s3_objects: dict[str, bytes] = field(default_factory=dict)
    s3_multipart_uploads: dict[str, str] = field(default_factory=dict)
    detect_s3_outage: bool = True
    failed_check: dict[str, str] = field(default_factory=lambda: {"workloadId": "sign-in-providers"})
    fault: str = ""
    reachable: bool = True
    recovers: bool = True
    scaling_enabled: bool = True
    scale_in_enabled: bool = True
    requests_by_minute: dict[int, int] = field(default_factory=dict)
    _scale_out_pending: bool = False
    _scale_in_pending: bool = False
    _last_scaled_minute: int = -1
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def __post_init__(self) -> None:
        count = 2 if self.variant is StackVariant.HIGH_AVAILABILITY else 1
        self.min_tasks = count
        self.max_tasks = 2
        self.desired = count
        self.tasks = [task_arn(number) for number in range(1, count + 1)]
        self.created = dict.fromkeys(self.tasks, (START - dt.timedelta(hours=1)).isoformat())
        self._next_task = count + 1
        self.alarms = {name: "OK" for name in (*ALARMS.values(), STOP_ALARM)}
        self.parameters = {
            "StackVariant": self.variant.template_value, "WatchdogMode": "Act", "ServerImageUri": FIRST_IMAGE,
            "QualificationFault": "", "FeatureChangeWebhookSecretArn": "", "ApplicationDatabasePasswordGeneration": "",
            **self.parameters}

    def note_request(self) -> None:
        minute = int(self.time.now // SCALE_WINDOW_SECONDS)
        self.requests_by_minute[minute] = self.requests_by_minute.get(minute, 0) + 1
        self.evaluate_scaling()

    def evaluate_scaling(self) -> None:
        current_minute = int(self.time.now // SCALE_WINDOW_SECONDS)
        if self._should_scale_out(current_minute):
            self._scale_out_pending = True
            self.time.after(SCALE_OUT_DELAY_SECONDS, self.scale_out)
        if self._should_scale_in(current_minute):
            self._scale_in_pending = True
            self.time.after(SCALE_IN_DELAY_SECONDS, self.scale_in)

    def _should_scale_out(self, current_minute: int) -> bool:
        if not self.scaling_enabled or self._scale_out_pending or self.desired >= self.max_tasks:
            return False
        window = range(current_minute - SCALE_OUT_PERIODS, current_minute)
        if window.start <= self._last_scaled_minute or window.start < 0:
            return False
        threshold = SCALE_OUT_REQUESTS_PER_TASK * self.desired
        return all(self.requests_by_minute.get(minute, 0) >= threshold for minute in window)

    def _should_scale_in(self, current_minute: int) -> bool:
        if not self.scale_in_enabled or self._scale_in_pending or self.desired <= self.min_tasks:
            return False
        window = range(current_minute - SCALE_IN_PERIODS, current_minute)
        if window.start <= self._last_scaled_minute or window.start < 0:
            return False
        threshold = SCALE_IN_REQUESTS_PER_TASK * self.desired
        return all(self.requests_by_minute.get(minute, 0) < threshold for minute in window)

    def scale_out(self) -> None:
        self._scale_out_pending = False
        if self.desired < self.max_tasks:
            self.desired += 1
            self._last_scaled_minute = int(self.time.now // SCALE_WINDOW_SECONDS)
            self.start_task()

    def scale_in(self) -> None:
        self._scale_in_pending = False
        current_minute = int(self.time.now // SCALE_WINDOW_SECONDS)
        if not self._should_scale_in(current_minute):
            return
        if self.desired > self.min_tasks and len(self.tasks) > self.min_tasks:
            self.desired -= 1
            self._last_scaled_minute = current_minute
            removed = self.tasks.pop()
            self.retire(removed, ("ServiceSchedulerInitiated", "Scaling activity initiated by autoscaling"),
                        {"exitCode": 0})

    @property
    def task_definition(self) -> str:
        return f"arn:aws:ecs:us-east-1:{ACCOUNT}:task-definition/server:{self.release}"

    @property
    def s3_denied(self) -> bool:
        if not isinstance(self.bucket_policy, dict):
            return False
        for stmt in self.bucket_policy.get("Statement") or []:
            if isinstance(stmt, dict) and stmt.get("Effect") == "Deny" and stmt.get("Principal") == {"AWS": TASK_ROLE_ARN}:
                return True
        return False

    def set_bucket_policy(self, policy: dict[str, Any] | None) -> None:
        self.bucket_policy = policy
        if self.s3_denied and self.detect_s3_outage:
            self.time.after(60, self._report_s3_unreachable)
        elif not self.s3_denied:
            self.time.after(60, self._clear_s3_unreachable)

    def _report_s3_unreachable(self) -> None:
        if self.s3_denied and self.detect_s3_outage:
            self.find(
                "object-storage-unreachable",
                severity="critical",
                title="Honua cannot reach its object storage",
                subject={"workloadId": "output-object-store"},
            )

    def _clear_s3_unreachable(self) -> None:
        if not self.s3_denied:
            self.findings = [item for item in self.findings if item["rule"] != "object-storage-unreachable"]

    def stop_task(self) -> str:
        stopped = self.tasks.pop(0)
        self.work_ends[stopped.rsplit("/", 1)[-1]] = self.time.now + SHUTDOWN_SECONDS
        self.reachable = self.reachable and bool(self.tasks)
        if self.recovers:
            self.time.after(60, self.start_task)
        return stopped

    def start_task(self) -> None:
        self.tasks.append(task_arn(self._next_task))
        self.created[self.tasks[-1]] = self.time.utc().isoformat()
        self._next_task += 1
        self.reachable = True

    def retire(self, arn: str, stop: tuple[str, str], container: dict[str, Any]) -> None:
        """A task ends the way ECS describes it: a stop code and a reason, and what became of its container."""
        now = self.time.utc().isoformat()
        self.stopped_tasks[arn] = {
            "createdAt": self.created.setdefault(arn, now), "stoppingAt": now, "stoppedAt": now, "stopCode": stop[0],
            "stoppedReason": stop[1], "containers": [{"name": "honua", "image": self.image, **container}]}

    def fail_to_start(self, reason: str, container: dict[str, Any]) -> None:
        self.retire(task_arn(self._next_task), ("TaskFailedToStart", reason), container)
        self._next_task += 1

    def write_log(self, **line: Any) -> None:
        now = self.time.utc()
        self.log.append({"timestamp": int(now.timestamp() * 1000), "logStreamName": "honua/honua/1",
                         "message": json.dumps({"@t": now.isoformat(), **line}, separators=(",", ":"))})

    def fail_over(self) -> str:
        self.reachable = False
        self.write_log(**DATABASE_UNAVAILABLE)
        self.find("rds-failover", subject={"targetId": DATABASE_ARN})
        self.find("rds-availability")
        self.find("self-check-unavailable", subject=self.failed_check)
        if self.recovers:
            self.time.after(70, self.finish_failover)
        return DATABASE_ARN

    def finish_failover(self) -> None:
        """RDS reports the completed failover at once and the new zones minutes later."""
        self.reachable = True
        event = {
            "SourceIdentifier": DATABASE, "SourceType": "db-instance", "EventCategories": ["failover"],
            "Message": "Multi-AZ instance failover completed", "Date": self.time.utc().isoformat()}
        self.time.after(self.failover_event_lag_seconds, lambda: self.database_events.append(event))
        self.time.after(ZONE_REPORT_LAG_SECONDS, lambda: setattr(self, "zones", self.zones[::-1]))

    def find(self, rule: str, **facts: Any) -> None:
        self.findings.append({
            "id": f"{rule}-{len(self.findings)}", "rule": rule, "severity": "warning", "title": f"A {rule} finding",
            "explanation": "", "subject": {}, "evidenceRefs": [], "detectedAt": self.time.utc().isoformat(), **facts})

    def report_watchdog_stage(self, stage: str, incident: str = "incident-1") -> None:
        """The server shows an incident as one finding: its latest stage, dated from its first sighting."""
        shown = next((item for item in self.findings if item["id"] == incident), None)
        first_seen = shown["detectedAt"] if shown else self.time.utc().isoformat()
        self.findings = [item for item in self.findings if item is not shown]
        self.findings.append({
            "id": incident, "rule": WATCHDOG_RULE, "severity": "warning", "title": f"Watchdog incident: {stage}",
            "detectedAt": first_seen})

    def raise_alarm(self, logical_id: str) -> None:
        name = ALARMS[logical_id]
        self.alarms[name] = "ALARM"
        self.alarm_history.setdefault(name, []).append(self.time.utc().isoformat())
        self.find("cloudwatch-alarm", title=self.alarm_title.format(name=name))

    def clear_alarms(self) -> None:
        self.alarms = dict.fromkeys(self.alarms, "OK")
        self.findings = [item for item in self.findings if item["rule"] != "cloudwatch-alarm"]

    def replace_tasks(self, release: int) -> None:
        self.release = release
        for arn in self.tasks:
            self.retire(arn, ("ServiceSchedulerInitiated", "Scaling activity initiated by (deployment ecs-svc/1)"),
                        {"exitCode": 0})
        self.tasks = []
        for _ in range(self.desired):
            self.start_task()

    def deploy(self, release: int, status: str) -> None:
        now = self.time.utc().isoformat()
        ended = {} if status == "IN_PROGRESS" else {"finishedAt": now}
        self.deployments.append({"release": release, "status": status, "createdAt": now, **ended})
        self.record_event((INSTALL_ID, "Service"), "UPDATE_IN_PROGRESS")

    def record_event(self, resource: tuple[str, str], status: str, reason: str = "") -> None:
        """Newest first, as CloudFormation lists them. A stack reports itself as one of its own resources."""
        stack_id, logical_id = resource
        name = stack_id.split("/")[1]
        itself = logical_id == name
        self.stack_events.insert(0, {
            "StackId": stack_id, "StackName": name, "LogicalResourceId": logical_id,
            "PhysicalResourceId": stack_id if itself else f"{name}-{logical_id}-1",
            "ResourceType": "AWS::CloudFormation::Stack" if itself or logical_id == "LaunchStack"
            else f"AWS::ECS::{logical_id}",
            "ResourceStatus": status, "Timestamp": self.time.utc().isoformat(),
            **({"ResourceStatusReason": reason} if reason else {})})

    def update_stacks(self, status: str, reason: str = "") -> None:
        for stack_id, name in ((STACK_ID, STACK_NAME), (INSTALL_ID, INSTALL_NAME)):
            self.record_event((stack_id, name), status, reason)

    def finish_deployment(self) -> None:
        for item in self.deployments:
            if item["status"] == "IN_PROGRESS":
                item.update(status="SUCCESSFUL", finishedAt=self.time.utc().isoformat())


class FakeUpdates:
    """What CloudFormation and ECS do with each change set the suite may execute."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.change_sets: dict[str, dict[str, Any]] = {}
        self.latest_release = 1
        self.monitors = True

    def execute(self, name: str) -> None:
        world, change = self.world, self.change_sets.pop(name)
        world.status, world.updated = "UPDATE_IN_PROGRESS", world.time.utc().isoformat()
        world.rollback = change["rollback"]
        world.update_stacks("UPDATE_IN_PROGRESS")
        world.record_event((STACK_ID, "LaunchStack"), "UPDATE_IN_PROGRESS")
        world.record_event((INSTALL_ID, "TaskDefinition"), "UPDATE_IN_PROGRESS")
        world.time.after(5, lambda: world.record_event((INSTALL_ID, "TaskDefinition"), "UPDATE_COMPLETE"))
        self.latest_release += 1
        prior, release = (world.release, dict(world.parameters)), self.latest_release
        world.parameters.update(change["overrides"])
        if world.parameters["QualificationFault"] == "ServeErrors":
            world.time.after(120, lambda: self._serve_errors(release, prior))
        elif (BAD_IMAGE in change["overrides"].values() or "FeatureChangeWebhookSecretArn" in change["overrides"]
              or world.parameters["QualificationFault"] == "CrashAtStart"):
            world.time.after(30, lambda: world.deploy(release, "STOPPED"))
            world.time.after(40, lambda: self._fail_to_start(change["overrides"]))
            if BAD_IMAGE in change["overrides"].values():
                world.time.after(60, lambda: world.find("ecs-task-stopped"))
                world.time.after(180, lambda: world.find("ecs-task-crash-loop"))
            world.time.after(240, lambda: self._roll_back(prior, "ecs-deployment-failed"))
        else:
            world.time.after(RELEASE_SECONDS, lambda: self._start_release(release))

    def _fail_to_start(self, overrides: dict[str, str]) -> None:
        if BAD_IMAGE in overrides.values():
            self.world.fail_to_start("Task failed to start", {"image": BAD_IMAGE, "reason": IMAGE_PULL_REASON})
        elif "FeatureChangeWebhookSecretArn" in overrides:
            self.world.fail_to_start(MISSING_SECRET_REASON, {})
        else:
            self.world.fail_to_start("Essential container in task exited", {"exitCode": 1})

    def _start_release(self, release: int) -> None:
        world = self.world
        world.deploy(release, "IN_PROGRESS")
        if world.parameters["ApplicationDatabasePasswordGeneration"] != world.database_password:
            world.time.after(PASSWORD_CHANGE_SECONDS, self._change_password)
        world.time.after(TASK_REPLACEMENT_SECONDS, lambda: self._complete(release))

    def _change_password(self) -> None:
        self.world.database_password = self.world.parameters["ApplicationDatabasePasswordGeneration"]
        self.world.reachable = False

    def _complete(self, release: int) -> None:
        self.world.finish_deployment()
        self.world.image = self.world.parameters["ServerImageUri"]
        self.world.replace_tasks(release)
        self.world.record_event((INSTALL_ID, "Service"), "UPDATE_COMPLETE")
        monitoring = self.world.rollback["MonitoringTimeInMinutes"] * 60 if self.monitors else 0
        self.world.time.after(20 + monitoring, self._finish_update)

    def _finish_update(self) -> None:
        self.world.status = "UPDATE_COMPLETE"
        self.world.update_stacks("UPDATE_COMPLETE")

    def _serve_errors(self, release: int, prior: tuple[int, dict[str, str]]) -> None:
        world = self.world
        world.deploy(release, "SUCCESSFUL")
        world.replace_tasks(release)
        world.fault = "ServeErrors"
        world.time.after(240, lambda: world.raise_alarm("OpsAlarmTarget5xx"))
        if alarm_arn(ALARMS["OpsAlarmTarget5xx"]) in (item["Arn"] for item in world.rollback["RollbackTriggers"]):
            world.time.after(250, lambda: self._roll_back(prior, ""))
        else:
            world.time.after(250, lambda: setattr(world, "status", "UPDATE_COMPLETE"))

    def _roll_back(self, prior: tuple[int, dict[str, str]], finding: str) -> None:
        world = self.world
        if finding:
            world.find(finding)
            world.record_event((INSTALL_ID, "Service"), "UPDATE_FAILED",
                               "Resource handler returned message: ECS Deployment Circuit Breaker was triggered")
        world.status = "UPDATE_ROLLBACK_IN_PROGRESS"
        world.update_stacks(world.status, "a resource failed to update" if finding else (
            f"The following CloudWatch Alarms were in ALARM state: {ALARMS['OpsAlarmTarget5xx']}"))
        if not world.recovers:
            return

        def restored() -> None:
            world.parameters = prior[1]
            world.deploy(prior[0], "SUCCESSFUL")
            world.replace_tasks(prior[0])
            world.record_event((INSTALL_ID, "Service"), "UPDATE_COMPLETE")
            world.fault = ""
            world.status = "UPDATE_ROLLBACK_COMPLETE"
            world.update_stacks(world.status)
            world.time.after(60, world.clear_alarms)

        world.time.after(60, restored)


class FakeAws:
    """Answers the AWS CLI calls of the suite and refuses any other."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.updates = FakeUpdates(world)
        self.experiment_tokens: dict[str, str] = {}
        self.overrides: dict[tuple[str, str], Callable[..., dict[str, Any]]] = {}
        self.registered: set[str] = set()
        self.agents_register = True
        self.activation: dict[str, Any] = {}
        self.activated: set[str] = set()
        self.agent_cleans_up = [self.registered, self.activated]
        self.kill_stop_code = "EssentialContainerExited"
        self.killed_server: dict[str, Any] = {"exitCode": 137}

    def __call__(self, *command: str) -> dict[str, Any]:
        self.world.calls.append(command)
        self.world.time.advance(CALL_SECONDS)
        service, operation, *args = command
        options = dict(zip(args[::2], args[1::2])) if len(args) % 2 == 0 else {}
        if override := self.overrides.get((service, operation)):
            return override(*command)
        handler = getattr(self, f"{service}_{operation}".replace("-", "_"), None)
        if handler is None:
            raise AssertionError(f"the suite made an unexpected AWS call: {service} {operation}")
        return handler(options, list(args))

    def did(self, service: str, operation: str) -> int:
        return sum(1 for call in self.world.calls if call[:2] == (service, operation))

    def cloudformation_describe_stacks(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        world = self.world
        tags = {
            "HonuaGate": "true", "honua:qualification": "true", "honua:chaos-target": "true",
            "honua:stack-name": STACK_NAME, "honua:stack-role": "ephemeral-test", "honua:lifecycle": "ephemeral",
            "honua:stack-variant": world.variant.template_value, "HonuaStack": STACK_NAME,
            "aws:cloudformation:stack-name": STACK_NAME,
            **(VARIANT_TAG if world.variant is StackVariant.HARD_KILL else {}), **world.extra_stack_tags}
        nested = options["--stack-name"] == INSTALL_ID
        return {"Stacks": [{
            "StackId": INSTALL_ID if nested else STACK_ID, "StackName": INSTALL_NAME if nested else STACK_NAME,
            "StackStatus": world.status, "LastUpdatedTime": world.updated,
            "Tags": [{"Key": key, "Value": value} for key, value in tags.items()],
            "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in world.parameters.items()],
            "Outputs": [{"OutputKey": "HonuaUrl", "OutputValue": ORIGIN}]}]}

    def cloudformation_list_stack_resources(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        found = INSTALL_RESOURCES if options["--stack-name"] == INSTALL_ID else {"LaunchStack": INSTALL_ID}
        return {"StackResourceSummaries": [
            {"LogicalResourceId": key, "PhysicalResourceId": value} for key, value in found.items()]}

    def cloudformation_describe_change_set(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        rollback = self.updates.change_sets[options["--change-set-name"]]["rollback"]
        return {"Status": "CREATE_COMPLETE", "RollbackConfiguration": rollback, "Changes": [{"Type": "Resource", "ResourceChange": {
            "LogicalResourceId": "LaunchStack", "Action": "Modify", "Replacement": "False"}}]}

    def cloudformation_execute_change_set(self, _options: dict[str, str], args: list[str]) -> dict[str, Any]:
        assert "--no-disable-rollback" in args
        options = dict(zip(args[:-1:2], args[1::2]))
        self.updates.execute(options["--change-set-name"])
        return {}

    def cloudformation_delete_change_set(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        self.updates.change_sets.pop(options["--change-set-name"], None)
        return {}

    def cloudformation_describe_stack_events(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        return {"StackEvents": [item for item in self.world.stack_events if item["StackId"] == options["--stack-name"]]}

    def rds_describe_events(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        return {"Events": self.world.database_events}

    def ecs_describe_services(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        world = self.world
        world.evaluate_scaling()
        return {"services": [{
            "serviceArn": SERVICE_ARN, "taskDefinition": world.task_definition, "desiredCount": world.desired,
            "runningCount": len(world.tasks), "events": [
                {"id": arn, "createdAt": at, "message": f"(service server) has started 1 tasks: (task {arn})."}
                for arn, at in world.created.items()], "deployments": [{"status": "PRIMARY", "rolloutState": "COMPLETED"}]}]}

    def ecs_list_tasks(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        stopped = options.get("--desired-status") == "STOPPED"
        return {"taskArns": list(self.world.stopped_tasks if stopped else self.world.tasks)}

    def ecs_describe_tasks(self, _options: dict[str, str], args: list[str]) -> dict[str, Any]:
        asked = args[args.index("--tasks") + 1:]
        running = [{"taskArn": arn, "lastStatus": "RUNNING", "createdAt": self.world.created.get(arn, START.isoformat()),
                    "containers": [{"name": "honua", "image": self.world.image}]}
                   for arn in self.world.tasks if arn in asked]
        return {"tasks": running + [{"taskArn": arn, "lastStatus": "STOPPED", **facts}
                                    for arn, facts in self.world.stopped_tasks.items() if arn in asked]}

    def ecs_list_service_deployments(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        since = options["--created-at"].removeprefix("after=")
        return {"serviceDeployments": [{"serviceDeploymentArn": f"deployment-{index}"}
                                       for index, item in enumerate(self.world.deployments) if item["createdAt"] > since]}

    def ecs_describe_service_deployments(self, _options: dict[str, str], args: list[str]) -> dict[str, Any]:
        chosen = [self.world.deployments[int(arn.rsplit("-", 1)[1])] for arn in args[1:]]
        return {"serviceDeployments": [
            {**{key: item[key] for key in ("status", "createdAt", "finishedAt") if key in item},
             "targetServiceRevision": {"arn": f"revision-{item['release']}"}} for item in chosen]}

    def ecs_describe_service_revisions(self, _options: dict[str, str], args: list[str]) -> dict[str, Any]:
        prefix = self.world.task_definition.rsplit(":", 1)[0]
        return {"serviceRevisions": [
            {"serviceRevisionArn": arn, "taskDefinition": f"{prefix}:{arn.rsplit('-', 1)[1]}"} for arn in args[1:]]}

    def ecs_describe_task_definition(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        raise AssertionError("ecs describe-task-definition is explicitly denied for HonuaGateRunsItself")

    def s3api_get_bucket_policy(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == STORAGE_BUCKET
        if self.world.bucket_policy is None:
            raise AwsCommandError("aws s3api get-bucket-policy failed (NoSuchBucketPolicy)", "NoSuchBucketPolicy")
        return {"Policy": json.dumps(self.world.bucket_policy)}

    def s3api_put_bucket_policy(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == STORAGE_BUCKET
        self.world.set_bucket_policy(json.loads(options["--policy"]))
        return {}

    def s3api_delete_bucket_policy(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == STORAGE_BUCKET
        self.world.set_bucket_policy(None)
        return {}

    def s3api_list_objects_v2(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == STORAGE_BUCKET
        prefix = options.get("--prefix", "")
        return {"Contents": [{"Key": key} for key in sorted(self.world.s3_objects) if key.startswith(prefix)]}

    def s3api_list_multipart_uploads(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == STORAGE_BUCKET
        prefix = options.get("--prefix", "")
        return {"Uploads": [
            {"Key": key, "UploadId": upload_id}
            for key, upload_id in sorted(self.world.s3_multipart_uploads.items())
            if key.startswith(prefix)
        ]}

    def elbv2_describe_target_health(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        return {"TargetHealthDescriptions": [
            {"Target": {"Id": f"10.0.0.{int(arn.rsplit('/', 1)[-1], 16)}", "Port": 8080},
             "TargetHealth": {"State": "healthy"}} for arn in self.world.tasks]}

    def rds_describe_db_instances(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        available = self.world.variant is StackVariant.HIGH_AVAILABILITY
        return {"DBInstances": [{
            "DBInstanceIdentifier": DATABASE, "DBInstanceStatus": "available", "MultiAZ": available,
            "AvailabilityZone": self.world.zones[0], "SecondaryAvailabilityZone": self.world.zones[1]}]}

    def cloudwatch_describe_alarms(self, _options: dict[str, str], args: list[str]) -> dict[str, Any]:
        found: dict[str, list[dict[str, Any]]] = {"MetricAlarms": [], "CompositeAlarms": []}
        for name in values_of("--alarm-names", args):
            if name in self.world.alarms and alarm_type(name) in asked_alarm_types(args):
                found[f"{alarm_type(name)}s"].append({
                    "AlarmName": name, "StateValue": self.world.alarms[name],
                    "StateTransitionedTimestamp": self.world.alarm_history.get(name, [LONG_AGO])[-1]})
        return found

    def cloudwatch_describe_alarm_history(self, _options: dict[str, str], args: list[str]) -> dict[str, Any]:
        if "CompositeAlarm" in asked_alarm_types(args):
            raise AwsCommandError("aws cloudwatch describe-alarm-history failed (AccessDenied)", "AccessDenied")
        [name] = values_of("--alarm-name", args)
        times = self.world.alarm_history.get(name, []) if alarm_type(name) == "MetricAlarm" else []
        return {"AlarmHistoryItems": [
            {"Timestamp": at, "HistorySummary": "Alarm updated from OK to ALARM"} for at in times]}

    def logs_filter_log_events(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        """Terms with a question mark are alternatives, and a quoted phrase must appear as it is."""
        assert options["--log-group-name"] == LOG_GROUP
        started, ended = int(options["--start-time"]), int(options["--end-time"])
        pattern = options["--filter-pattern"]
        terms = [pattern.strip('"')] if pattern.startswith('"') else [term.strip("?") for term in pattern.split()]
        found = [line for line in self.world.log if started <= line["timestamp"] <= ended
                 and any(term in line["message"] for term in terms)]
        limit = int(options["--max-items"])
        return {"events": found[:limit], **({"NextToken": "more"} if len(found) > limit else {})}

    def secretsmanager_put_secret_value(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        with open(options["--secret-string"].removeprefix("file://"), encoding="utf-8") as stream:
            self.world.parameters["stored-user"] = json.load(stream)["username"]
        return {"VersionId": "v2", "VersionStages": ["AWSCURRENT"]}

    def fis_list_experiment_templates(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        """Two pages, with the wanted templates on the second."""
        if "--next-token" not in options:
            return {"experimentTemplates": [{"id": "EXTother", "tags": {"HonuaGate": "false"}}], "nextToken": "2"}
        return {"experimentTemplates": [
            {"id": template_id, "tags": template["tags"]} for template_id, template in self.templates().items()]}

    def fis_get_experiment_template(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        return {"experimentTemplate": self.templates()[options["--id"]]}

    def fis_start_experiment(self, _options: dict[str, str], args: list[str]) -> dict[str, Any]:
        """AWS answers a client token it has seen with the experiment it started then, and starts none."""
        template_id = args[args.index("--experiment-template-id") + 1]
        token = args[args.index("--client-token") + 1]
        if token in self.experiment_tokens:
            return {"experiment": {"id": self.experiment_tokens[token], "state": {"status": "completed"}}}
        experiment_id = self.experiment_tokens[token] = f"EXP{len(self.experiment_tokens) + 1}"
        failover = template_id == "EXTdb"
        self.world.experiment = {
            "id": experiment_id, "status": "initiating", "reason": "", "target": "", "resolved": ""}

        def run() -> None:
            self.world.experiment.update(status="running", resolved=DATABASE_ARN if failover else self.world.tasks[0])

        def act() -> None:
            if template_id == "EXTharsh":
                self._kill_server()
                return
            stopped = self.world.fail_over() if failover else self.world.stop_task()
            self.world.experiment.update(status="completed", target=stopped, ended=self.world.time.utc().isoformat())
            if not failover:
                self.world.retire(stopped, ("UserInitiated", "Task stopped by AWS FIS (Experiment ID: EXP1)"),
                                  {"exitCode": 137})

        self.world.time.after(EXPERIMENT_START_SECONDS, run)
        self.world.time.after(EXPERIMENT_START_SECONDS + EXPERIMENT_ACTION_SECONDS, act)
        return {"experiment": {"id": experiment_id, "state": {"status": "initiating"}}}

    def _kill_server(self) -> None:
        """The server is gone at once, and the agent then takes its registration back before the task has stopped."""
        killed = self.world.stop_task()
        self.world.work_ends[killed.rsplit("/", 1)[-1]] = self.world.time.now
        self.world.experiment.update(status="completed", target=killed, ended=self.world.time.utc().isoformat())
        self.world.retire(killed, (self.kill_stop_code, "Essential container in task exited"), self.killed_server)
        for held in self.agent_cleans_up:
            self.world.time.after(20, lambda held=held: held.discard(killed))

    def ssm_describe_instance_information(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        [asked] = json.loads(options["--filters"])
        assert asked["Key"] == "tag:ECS_TASK_ARN"
        self._register_running_tasks()
        return {"InstanceInformationList": [{"InstanceId": f"mi-{task[-4:]}", "PingStatus": "Online"}
                                            for task in asked["Values"] if task in self.registered]}

    def ssm_describe_activations(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        return {"ActivationList": [
            {"ActivationId": f"act-{task[-4:]}", "Tags": [{"Key": "ECS_TASK_ARN", "Value": task}],
             "RegistrationLimit": 1, "CreatedDate": START.isoformat(),
             "ExpirationDate": (START + dt.timedelta(minutes=10)).isoformat(), **self.activation}
            for task in sorted(self.activated)]}

    def _register_running_tasks(self) -> None:
        if self.agents_register and self.world.variant is StackVariant.HARD_KILL:
            self.registered |= set(self.world.tasks)
            self.activated |= set(self.world.tasks)

    def fis_get_experiment(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        state = self.world.experiment
        action = {"state": {"status": state["status"]}, **({"endTime": state["ended"]} if "ended" in state else {})}
        return {"experiment": {"id": state["id"], "actions": {"action": action},
                               "state": {"status": state["status"], "reason": state["reason"]}}}

    def fis_list_experiment_resolved_targets(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        """AWS refuses the listing until the experiment has resolved its targets."""
        if self.world.experiment["status"] == "initiating":
            raise AwsCommandError(
                "aws fis list-experiment-resolved-targets failed (ValidationException)", "ValidationException")
        return {"resolvedTargets": [
            {"resourceType": "x", "targetName": "t", "targetInformation": {"arn": self.world.experiment["resolved"]}}]}

    def fis_stop_experiment(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        self.world.experiment["status"] = "stopped"
        return {}

    def templates(self) -> dict[str, dict[str, Any]]:
        return {
            "EXTkill": fis_template("ecs_task_kill", self.world.variant),
            "EXTjob": fis_template("worker_killed_mid_job", self.world.variant),
            "EXTdb": fis_template("database_failover", self.world.variant),
            "EXTharsh": fis_template("worker_killed_without_warning", self.world.variant),
        }


# CloudFormation puts a stack's tags on its experiment templates, over a template's own tag of the same key.
EXPERIMENTS_STACK_TAGS = {"honua:stack-role": "fis-harness"}


def fis_template(case_id: str, variant: StackVariant) -> dict[str, Any]:
    """A stored experiment template, as the companion stack creates it."""
    scope = {"HonuaGate": "true", "honua:chaos-target": "true", "honua:stack-name": STACK_NAME}
    failover = case_id == "database_failover"
    if failover:
        action = {"actionId": "aws:rds:reboot-db-instances", "parameters": {"forceFailover": "true"}}
        target = {"resourceTags": {**scope, "honua:stack-variant": "high-availability"}, "selectionMode": "ALL", "resourceType": "aws:rds:db",
                  "filters": [{"path": "DBInstanceIdentifier", "values": [DATABASE]}]}
    else:
        killed = case_id == "worker_killed_without_warning"
        action = {"actionId": "aws:ecs:task-kill-process", "parameters": {
            "processName": "Honua.Server", "signal": "SIGKILL", "installDependencies": "false"}} if killed else {
                "actionId": "aws:ecs:stop-task"}
        target = {"resourceTags": {**scope, **({"honua:stack-variant": "standard"} if killed else {})}, "selectionMode": "COUNT(1)", "resourceType": "aws:ecs:task", "filters": [
            {"path": "LastStatus", "values": ["RUNNING"]},
            {"path": "ClusterArn", "values": [f"arn:aws:ecs:us-east-1:{ACCOUNT}:cluster/{CLUSTER}"]},
            {"path": "Group", "values": ["service:server"]}]}
    alarms = (STOP_ALARM, ALARMS["OpsAlarmNoHealthyTargets"], ALARMS["OpsAlarmTarget5xx"])
    return {
        "roleArn": f"arn:aws:iam::{ACCOUNT}:role/{STACK_NAME}-fis-role",
        "targets": {"target": target}, "actions": {"action": action},
        "stopConditions": [{"source": "aws:cloudwatch:alarm", "value": alarm_arn(name)} for name in alarms],
        "experimentOptions": {"accountTargeting": "single-account", "emptyTargetResolutionMode": "fail"},
        "tags": {"honua:stack-variant": variant.template_value, "honua:chaos-case": case_id,
                 "Name": f"{STACK_NAME}-{case_id.replace('_', '-')}", **scope, **EXPERIMENTS_STACK_TAGS},
    }
