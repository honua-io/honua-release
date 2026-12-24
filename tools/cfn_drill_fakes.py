"""An in-memory gate account and the installs in it, for the drill tests.

The account answers as the lane role sees it, pages its lists, and reports an update as running before it ends.
An installed server answers only while its service runs a task, from its own database, files and credentials.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
import copy
from dataclasses import dataclass, field
import datetime as dt
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

from gate_lane_role_fake import as_gate_lane
from launch_stack_aws import AwsCommandError
from live_failure_suite.waiting import Clock
from native_ecs_attempt import RetryableStackRead

ACCOUNT = "000000000000"
OPERATOR_KEY = "source-key"
OPERATOR_KEY_ID = "source-key-id"
OPERATOR_SESSION = "source-session"
PAGE = 2
CREATE_SECONDS = 1500
DATABASE_SECONDS = 600
# The last update's end is still what the stack reports when the request for the next one returns.
UPDATE_STARTS_SECONDS = 3
UPDATE_SECONDS = 300
# ECS starts one task with a new service; scaling to zero then gives it this long to end.
FIRST_TASK_STOPS_SECONDS = 100
# What the install template declares, with the defaults a customer gets.
INSTALL_PARAMETERS = {
    "NamePrefix": "honua", "Size": "Small", "Availability": "Standard", "CpuArchitecture": "ARM64", "Protection": "Contain",
    "WatchdogMode": "Act", "DeletionProtection": "true", "BackupRetentionDays": "35", "AdminEmail": "",
    "OpsNotificationEmail": "", "ServerImageUri": "", "MinTasks": "-1", "MaxTasks": "-1", "RestoreSnapshotIdentifier": "",
    "RestoreSecretArns": "", "WrappingKmsKeyArns": ""}
STARTED = dt.datetime(2027, 1, 5, tzinfo=dt.timezone.utc)


def install_template(**changed: str) -> dict:
    return {"Mappings": {"Published": {"PostgresClient": {"Image": "client@sha256:5"}}},
            "Parameters": {name: {"Type": "String", "Default": default}
                           for name, default in {**INSTALL_PARAMETERS, **changed}.items()}}


def defaults_of(template: dict) -> dict[str, str]:
    return {name: declared["Default"] for name, declared in template["Parameters"].items() if "Default" in declared}


@dataclass
class Time:
    now: float = 0.0

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def utc(self) -> dt.datetime:
        return STARTED + dt.timedelta(seconds=self.now)

    def clock(self) -> Clock:
        return Clock(lambda: self.now, self.advance, self.utc)


@dataclass
class Data:
    """What a database snapshot carries."""
    features: dict[str, dict] = field(default_factory=dict)
    attachments: dict[str, str] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=lambda: {OPERATOR_KEY: OPERATOR_KEY_ID})
    sessions: set[str] = field(default_factory=lambda: {OPERATOR_SESSION})
    imported: bool = False
    published: bool = False


@dataclass
class Stack:
    name: str
    parameters: dict[str, str]
    tags: list[dict[str, str]]
    created: float
    resources: dict[str, tuple[str, str]] = field(default_factory=dict)
    outputs: dict[str, str] = field(default_factory=dict)
    status: str = "CREATE_IN_PROGRESS"
    updated: str = ""
    template: dict = field(default_factory=dict)
    update: tuple[float, dict[str, str], dict] | None = None
    data: Data = field(default_factory=Data)
    files: dict[str, bytes] = field(default_factory=dict)
    image: str = ""

    @property
    def id(self) -> str:
        return f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/{self.name}/guid"

    @property
    def tasks(self) -> int:
        return 0 if self.parameters.get("MinTasks") == "0" else 1


class FakeAccount:
    def __init__(self) -> None:
        self.time = Time()
        self.stacks: dict[str, Stack] = {}
        self.snapshots: dict[str, Data] = {}
        self.change_sets: dict[str, dict[str, Any]] = {}
        self.change_set_refusal = ""
        self.templates: dict[str, dict] = {}
        self.calls: list[tuple[str, ...]] = []
        self.kept_on_delete: dict[str, str] = {}
        self.interrupted = False
        self.throttled_reads = 0
        self.log_groups: list[str] = []
        self.before_call: Callable[[tuple[str, ...]], None] = lambda _command: None
        self.invalidate, self.copy_files, self.invalidation_health = True, True, "HEALTHY"
        self.service = FakeInstalls(self)
        self._as_lane = as_gate_lane(self._answer)

    def __call__(self, *command: str) -> dict:
        self.calls.append(command)
        self.before_call(command)
        return self._as_lane(*command)

    def stack(self, reference: str) -> Stack:
        name = reference.split("/")[1] if "/" in reference else reference
        if name not in self.stacks:
            raise AwsCommandError("no such stack", "ValidationError")
        self._progress(self.stacks[name])
        return self.stacks[name]

    def _progress(self, stack: Stack) -> None:
        if stack.status == "CREATE_IN_PROGRESS" and self.time.now >= stack.created + CREATE_SECONDS:
            stack.status = "CREATE_COMPLETE"
        if stack.update is None or self.time.now < stack.update[0]:
            return
        starts, parameters, template = stack.update
        if stack.status != "UPDATE_IN_PROGRESS":
            stack.status, stack.updated = "UPDATE_IN_PROGRESS", self.time.utc().isoformat()
        if self.time.now >= starts + UPDATE_SECONDS:
            stack.parameters, stack.template = parameters, template
            stack.image = stack.parameters["ServerImageUri"].split("@")[1]
            stack.status, stack.update = "UPDATE_COMPLETE", None

    def _answer(self, service: str, operation: str, *args: str) -> dict:
        if operation == "wait":
            if self.interrupted:
                raise KeyboardInterrupt
            if args[0] == "stack-create-complete":
                self.time.advance(CREATE_SECONDS)
            return {}
        options = {name: value for name, value in zip(args, args[1:] + ("",)) if name.startswith("--")}
        return getattr(self, f"{service}_{operation}".replace("-", "_"))(options)

    @staticmethod
    def _page(items: list, key: str, options: dict) -> dict:
        start = int(options.get("--next-token", 0))
        more = {"NextToken": str(start + PAGE)} if start + PAGE < len(items) else {}
        return {key: items[start:start + PAGE], **more}

    def cloudformation_create_stack(self, options: dict) -> dict:
        parameters = {item["ParameterKey"]: item["ParameterValue"] for item in json.loads(options["--parameters"])}
        stack = Stack(options["--stack-name"], parameters, json.loads(options["--tags"]), self.time.now)
        if "--template-url" in options:
            stack.template = self._published(options)
            self._refuse_undeclared(parameters, stack.template)
            stack.parameters = {**defaults_of(stack.template), **parameters}
        self.stacks[stack.name] = stack
        if "--template-url" in options:
            self._install(stack)
        else:
            self._run_steps(stack, json.loads(Path(options["--template-body"].removeprefix("file://")).read_text()))
        return {"StackId": stack.id}

    def _published(self, options: dict) -> dict:
        if options["--template-url"] not in self.templates:
            raise AwsCommandError("S3 error: The specified key does not exist.", "ValidationError")
        return self.templates[options["--template-url"]]

    @staticmethod
    def _refuse_undeclared(names: Iterable[str], template: dict) -> None:
        if undeclared := sorted(set(names) - set(template["Parameters"])):
            raise AwsCommandError(f"Parameters: {undeclared} do not exist in the template", "ValidationError")

    def cloudformation_get_template_summary(self, options: dict) -> dict:
        return {"Parameters": [{"ParameterKey": name, "DefaultValue": default, "ParameterType": "String", "NoEcho": False}
                               for name, default in defaults_of(self._published(options)).items()]}

    def cloudformation_get_template(self, options: dict) -> dict:
        return {"TemplateBody": self.stack(options["--stack-name"]).template, "StagesAvailable": ["Original", "Processed"]}

    def _install(self, stack: Stack) -> None:
        name, given = stack.name, stack.parameters
        if snapshot := given.get("RestoreSnapshotIdentifier"):
            stack.data = copy.deepcopy(self.snapshots[snapshot])
        stack.image = given["ServerImageUri"].split("@")[1]
        kinds = {"Cluster": "AWS::ECS::Cluster", "Database": "AWS::RDS::DBInstance", "ApplicationLogs": "AWS::Logs::LogGroup",
                 "ExecutionRole": "AWS::IAM::Role", "Service": "AWS::ECS::Service"}
        physical = {"Cluster": f"{name}-Cluster-x", "Database": f"{name}-database-x", "ExecutionRole": f"{name}-ExecutionRole-x",
                    "ApplicationLogs": f"/honua/{name}/server", "Service": f"arn:aws:ecs:x:y:service/{name}-Cluster-x/{name}-Service"}
        stack.resources = {logical: (kind, physical[logical]) for logical, kind in kinds.items()}
        stack.outputs = {
            "HonuaUrl": f"https://{name}.example.invalid", "RestoreSecretArns": f"{name}-owner-secret,{name}-audit-secret",
            "WrappingKmsKeyArns": f"{name}-key-1,{name}-key-2", "FilesBucketName": f"{name}-files",
            "StackEncryptionKeyArn": f"{name}-stack-key", "PrivateSubnetIds": "subnet-1,subnet-2",
            "TaskSecurityGroupId": f"{name}-sg"}

    def _run_steps(self, stack: Stack, template: dict) -> None:
        given = stack.parameters
        source, target = (self.stacks[given[name].removesuffix("-files")] for name in ("SourceBucket", "TargetBucket"))
        assert given["DatabaseOwnerSecretArn"] == f"{source.name}-owner-secret"
        assert given["DatabaseHost"] == f"{target.name}-database-x.rds" and set(given) == set(template["Parameters"])
        assert self.time.now >= target.created + CREATE_SECONDS + FIRST_TASK_STOPS_SECONDS, "a server task still runs"
        if self.invalidate:
            target.data.sessions.clear()
        if self.copy_files:
            target.files.update(source.files)
        stack.resources = {"InvalidationService": ("AWS::ECS::Service", f"{target.name}-Cluster-x/steps")}
        stack.outputs = {"FilesCopied": str(len(source.files))}

    def cloudformation_describe_stacks(self, options: dict) -> dict:
        stack = self.stack(options["--stack-name"])
        if stack.status == "UPDATE_IN_PROGRESS" and self.throttled_reads:
            self.throttled_reads -= 1
            raise RetryableStackRead("Rate exceeded")
        parameters = [{"ParameterKey": key, "ParameterValue": value} for key, value in stack.parameters.items()]
        return {"Stacks": [{
            "StackId": stack.id, "StackName": stack.name, "StackStatus": stack.status, "Tags": stack.tags,
            "Parameters": parameters, **({"LastUpdatedTime": stack.updated} if stack.updated else {}),
            "Outputs": [{"OutputKey": key, "OutputValue": value} for key, value in stack.outputs.items()]}]}

    def cloudformation_list_stacks(self, _options: dict) -> dict:
        return {"StackSummaries": [{"StackId": stack.id, "StackName": stack.name, "StackStatus": stack.status,
                                    "CreationTime": str(stack.created)} for stack in self.stacks.values()]}

    def cloudformation_list_stack_resources(self, options: dict) -> dict:
        stack = self.stack(options["--stack-name"])
        state = "DELETE_COMPLETE" if stack.status == "DELETE_COMPLETE" else "CREATE_COMPLETE"
        return self._page([
            {"LogicalResourceId": logical, "ResourceType": kind, "PhysicalResourceId": physical,
             "ResourceStatus": self.kept_on_delete.get(physical, state)}
            for logical, (kind, physical) in stack.resources.items()], "StackResourceSummaries", options)

    def cloudformation_describe_stack_events(self, options: dict) -> dict:
        stack = self.stack(options["--stack-name"])
        moments = [("Service", "CREATE_COMPLETE", CREATE_SECONDS), ("Database", "CREATE_COMPLETE", 60 + DATABASE_SECONDS),
                   ("Database", "CREATE_IN_PROGRESS", 60), ("Cluster", "CREATE_COMPLETE", 30)]
        return self._page([
            {"LogicalResourceId": logical, "ResourceStatus": status,
             "Timestamp": (STARTED + dt.timedelta(seconds=stack.created + seconds)).isoformat()}
            for logical, status, seconds in moments], "StackEvents", options)

    def cloudformation_update_stack(self, options: dict) -> dict:
        stack = self.stack(options["--stack-name"])
        self._start_update(stack, (self._requested_parameters(stack, options), stack.template))
        return {}

    def _start_update(self, stack: Stack, target: tuple[dict[str, str], dict]) -> None:
        stack.update = (self.time.now + UPDATE_STARTS_SECONDS, *target)

    def _target_template(self, stack: Stack, options: dict) -> dict:
        return self._published(options) if "--template-url" in options else stack.template

    def _requested_parameters(self, stack: Stack, options: dict) -> dict[str, str]:
        """The values the stack ends with: CloudFormation gives a parameter the request leaves out its default again."""
        template, requested = self._target_template(stack, options), json.loads(options["--parameters"])
        names = {item["ParameterKey"] for item in requested}
        self._refuse_undeclared(names, template)
        assert set(stack.parameters) & set(template["Parameters"]) <= names, "an update drops a parameter"
        return {**defaults_of(template), **{
            item["ParameterKey"]: stack.parameters[item["ParameterKey"]] if item.get("UsePreviousValue") else item["ParameterValue"]
            for item in requested}}

    def cloudformation_create_change_set(self, options: dict) -> dict:
        stack = self.stack(options["--stack-name"])
        self.change_sets[options["--change-set-name"]] = {
            "status": "FAILED" if self.change_set_refusal else "CREATE_COMPLETE",
            "target": (self._requested_parameters(stack, options), self._target_template(stack, options))}
        return {}

    def cloudformation_describe_change_set(self, options: dict) -> dict:
        return {"Status": self.change_sets[options["--change-set-name"]]["status"],
                **({"StatusReason": self.change_set_refusal} if self.change_set_refusal else {})}

    def cloudformation_execute_change_set(self, options: dict) -> dict:
        self._start_update(self.stack(options["--stack-name"]), self.change_sets[options["--change-set-name"]]["target"])
        return {}

    def cloudformation_delete_stack(self, options: dict) -> dict:
        self.stack(options["--stack-name"]).status = "DELETE_COMPLETE"
        return {}

    def rds_create_db_snapshot(self, options: dict) -> dict:
        owner = next(stack for stack in self.stacks.values() if f"{stack.name}-database-x" == options["--db-instance-identifier"])
        self.snapshots[options["--db-snapshot-identifier"]] = copy.deepcopy(owner.data)
        return {}

    def rds_describe_db_instances(self, options: dict) -> dict:
        return {"DBInstances": [{"Endpoint": {"Address": f"{options['--db-instance-identifier']}.rds"}}]}

    def rds_delete_db_instance(self, _options: dict) -> dict:
        raise AwsCommandError("no such database", "DBInstanceNotFound")

    def rds_delete_db_snapshot(self, options: dict) -> dict:
        if self.snapshots.pop(options["--db-snapshot-identifier"], None) is None:
            raise AwsCommandError("no such snapshot", "DBSnapshotNotFound")
        return {}

    def rds_describe_db_snapshots(self, options: dict) -> dict:
        return {"DBSnapshots": [{"DBSnapshotIdentifier": name} for name in self.snapshots
                                if name.startswith(options["--db-instance-identifier"])]}

    def logs_describe_log_groups(self, options: dict) -> dict:
        return {"logGroups": [{"logGroupName": name} for name in self.log_groups
                              if name.startswith(options["--log-group-name-prefix"])]}

    def ecs_list_tasks(self, options: dict) -> dict:
        if options["--service-name"] == "steps":
            return {"taskArns": ["steps-task"]}
        stack = self.stacks[options["--cluster"].removesuffix("-Cluster-x")]
        if options["--desired-status"] == "STOPPED":
            return {"taskArns": [] if stack.tasks else ["first-task"]}
        return {"taskArns": [f"{stack.name}-task"] * stack.tasks}

    def ecs_describe_tasks(self, options: dict) -> dict:
        if options["--tasks"] == "steps-task":
            return {"tasks": [{"healthStatus": self.invalidation_health, "containers": []}]}
        stack = self.stacks[options["--cluster"].removesuffix("-Cluster-x")]
        if options["--tasks"] == "first-task":
            ended = self.time.now >= stack.created + CREATE_SECONDS + FIRST_TASK_STOPS_SECONDS
            return {"tasks": [{"lastStatus": "STOPPED" if ended else "DEACTIVATING", "containers": []}]}
        return {"tasks": [{"attributes": [{"name": "ecs.cpu-architecture", "value": "arm64"}], "containers": [
            {"name": "postgis", "imageDigest": "sha256:" + "9" * 64}, {"name": "honua", "imageDigest": stack.image}]}]}


@dataclass
class Answer:
    status_code: int
    body: Any = None
    raw: bytes = b""

    @property
    def content(self) -> bytes:
        return self.raw or (b"" if self.body is None else json.dumps(self.body).encode())

    @property
    def headers(self) -> dict[str, str]:
        return {}

    def json(self) -> Any:
        return self.body


class FakeInstalls:
    """The HTTP side of every install in the account."""

    def __init__(self, account: FakeAccount) -> None:
        self._account = account
        self.queues_publishing = False
        self.before_answer: Callable[[Stack], None] = lambda _stack: None

    def send(self, method: str, url: str, **options: Any) -> Answer:
        assert options["allow_redirects"] is False and options["timeout"] > 0
        self._account.time.advance(0.1)
        parts = urlsplit(url)
        stack = self._account.stacks[parts.netloc.removesuffix(".example.invalid")]
        if stack.status == "DELETE_COMPLETE" or not stack.tasks:
            raise ConnectionError("no task answers")
        self.before_answer(stack)
        if parts.path == "/healthz/ready":
            return Answer(200, raw=b"Healthy")
        headers = options["headers"]
        if parts.path == "/api/v1/admin/auth/session":
            return Answer(200, {"isAuthenticated": headers["Cookie"].split("=", 1)[1] in stack.data.sessions})
        if headers.get("X-API-Key") not in stack.data.keys:
            return Answer(401)
        return self._route(stack, (method, parts.path), options)

    def _route(self, stack: Stack, request: tuple[str, str], options: dict) -> Answer:
        method, path = request
        if path.startswith(("/rest/", "/ogc/")) and not stack.data.published:
            return Answer(404)
        service = "/rest/services/restore_drill/FeatureServer"
        routes = (
            ("GET", "/api/v1/admin/(?:connections|api-keys)", lambda _: Answer(200, {"data": []})),
            ("POST", "/api/v1/admin/api-keys/([^/]+)/revoke", lambda found: self._revoke(stack, found[1])),
            ("POST", "/api/v1/admin/import/upload", lambda _: self._import(stack, options)),
            ("GET", "/api/v1/admin/import/jobs/job", lambda _: Answer(200, {
                "status": "Completed", "connectionId": "c1", "schema": "public", "physicalTableName": "restore_drill"})),
            ("POST", "/api/v1/admin/connections/c1/layers", lambda _: self._publish(stack, options["json"])),
            ("GET", "/api/v1/admin/connections/c1/layers/jobs/publish", lambda _: Answer(
                200, {"data": {"jobId": "publish", "status": "Completed", "storageLayerId": 7}})),
            ("GET", service, lambda _: Answer(200, {"layers": [{"id": 0}]})),
            ("GET", f"{service}/0/query", lambda _: Answer(200, {"objectIds": sorted(map(int, stack.data.features))})),
            ("POST", rf"{service}/0/(\d+)/addAttachment", lambda found: self._attach(stack, options)),
            ("GET", rf"{service}/0/\d+/attachments/(\d+)", lambda found: self._download(stack, found[1])),
            ("GET", "/ogc/features/collections/7/items", lambda _: Answer(
                200, {"type": "FeatureCollection", "features": list(stack.data.features.values())})),
            ("POST", "/ogc/features/collections/7/items", lambda _: self._create(stack, json.loads(options["data"]))),
            ("GET", r"/ogc/features/collections/7/items/(\d+)", lambda found: Answer(200, stack.data.features[found[1]])),
            ("DELETE", r"/ogc/features/collections/7/items/(\d+)", lambda found: self._delete(stack, found[1])))
        for verb, pattern, answer in routes:
            if verb == method and (found := re.fullmatch(pattern, path)):
                return answer(found)
        return Answer(404)

    @staticmethod
    def _revoke(stack: Stack, key_id: str) -> Answer:
        stack.data.keys = {key: known for key, known in stack.data.keys.items() if known != key_id}
        return Answer(200, {"data": {}})

    def _import(self, stack: Stack, options: dict) -> Answer:
        for feature in json.loads(options["files"]["file"][1])["features"]:
            self._create(stack, feature)
        stack.data.imported = True
        return Answer(200, {"data": {"jobId": "job"}})

    def _publish(self, stack: Stack, layer: dict) -> Answer:
        if not stack.data.imported:
            return Answer(404)
        stack.data.published = True
        assert layer["supportsAttachments"] is True, "a layer takes attachments only when it is published with them"
        if self.queues_publishing:
            return Answer(202, {"data": {"jobId": "publish", "status": "Queued"}})
        return Answer(200, {"data": {"storageLayerId": 7}})

    @staticmethod
    def _create(stack: Stack, feature: dict) -> Answer:
        feature_id = str(len(stack.data.features) + 1)
        stack.data.features[feature_id] = {**feature, "id": feature_id}
        return Answer(201, stack.data.features[feature_id])

    @staticmethod
    def _delete(stack: Stack, feature_id: str) -> Answer:
        del stack.data.features[feature_id]
        return Answer(204)

    @staticmethod
    def _attach(stack: Stack, options: dict) -> Answer:
        stack.files["attachments/native/one"] = options["files"]["attachment"][1]
        stack.data.attachments["1"] = "attachments/native/one"
        return Answer(200, {"addAttachmentResult": {"objectId": 1, "success": True}})

    @staticmethod
    def _download(stack: Stack, attachment: str) -> Answer:
        found = stack.files.get(stack.data.attachments[attachment])
        return Answer(404) if found is None else Answer(200, raw=found)
