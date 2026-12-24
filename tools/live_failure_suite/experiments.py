"""Runs one FIS experiment against the test install, and stops it when anything is out of order."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable

from .aws_calls import AwsCall, all_pages
from .gate_stack import GateStack, Installation
from .injectors import InjectionGuardError, TargetContext, build_fis_start_command, resolve_fis_template
from .models import CaseSpec
from .waiting import Deadline, StepTimeout

ENDED_EXPERIMENT_STATUSES = frozenset({"completed", "stopped", "failed", "cancelled"})
EXPERIMENT_LIMIT_SECONDS = 600.0
NEW_ALARM_LIMIT_SECONDS = 600.0
STOP_LIMIT_SECONDS = 180.0
STOP_TASK_ACTION = "aws:ecs:stop-task"
TARGET_TYPES = {STOP_TASK_ACTION: "aws:ecs:task", "aws:rds:reboot-db-instances": "aws:rds:db"}
STOP_ALARM_SOURCE = "aws:cloudwatch:alarm"
SERVICE_STOP_ALARMS = ("OpsAlarmNoHealthyTargets", "OpsAlarmTarget5xx")


class ExperimentFailed(RuntimeError):
    """The experiment did not run to completion against the intended target."""


def _expected_filters(spec: CaseSpec, installation: Installation) -> dict[str, list[str]]:
    if spec.injection.action_id == STOP_TASK_ACTION:
        return {
            "LastStatus": ["RUNNING"],
            "ClusterArn": [installation.resources["Cluster"]],
            "Group": [f"service:{installation.service_name}"],
        }
    return {"DBInstanceIdentifier": [installation.resources["Database"]]}


def _same_cluster(filters: dict[str, list[str]], installation: Installation) -> dict[str, list[str]]:
    """CloudFormation names a cluster by name, the template by ARN; compare both by name."""
    clusters = [value.rsplit("/", 1)[-1] for value in filters.get("ClusterArn", [])]
    return {**filters, "ClusterArn": [installation.resources["Cluster"]]} \
        if clusters == [installation.cluster_name] else filters


def require_own_target(template: dict[str, Any], spec: CaseSpec, stack: tuple[str, Installation]) -> None:
    """Refuse a template that can select anything but this install's own service tasks or database."""
    stack_name, installation = stack
    targets = list(template["targets"].values())
    if len(targets) != 1:
        raise InjectionGuardError("FIS template must define exactly one target")
    target = targets[0]
    if target.get("resourceArns"):
        raise InjectionGuardError("FIS template must select its target by tag, not by ARN")
    if target.get("resourceType") != TARGET_TYPES[spec.injection.action_id]:
        raise InjectionGuardError("FIS template selects another kind of resource")
    declared = target.get("filters") or []
    filters = {item.get("path"): list(item.get("values") or []) for item in declared}
    if len(filters) != len(declared) or _same_cluster(filters, installation) != _expected_filters(spec, installation):
        raise InjectionGuardError("FIS target filters do not name this install's own service or database")
    options = template.get("experimentOptions") or {}
    if (options.get("accountTargeting"), options.get("emptyTargetResolutionMode")) != ("single-account", "fail"):
        raise InjectionGuardError("FIS template must target one account and fail when it finds no target")
    if not str(template.get("roleArn", "")).endswith(f":role/{stack_name}-fis-role"):
        raise InjectionGuardError("FIS template does not run as this stack's own experiment role")


def stop_alarm_names(template: dict[str, Any], installation: Installation) -> tuple[str, ...]:
    """The template's stop alarms, which must include the install's own service alarms."""
    names = tuple(
        item["value"].split(":alarm:", 1)[-1] for item in template["stopConditions"]
        if item.get("source") == STOP_ALARM_SOURCE)
    missing = set(installation.alarm_names(SERVICE_STOP_ALARMS)) - set(names)
    if missing:
        raise InjectionGuardError("FIS template does not stop on this install's own service alarms")
    return names


@dataclass(frozen=True)
class PreparedExperiment:
    template_id: str
    stop_alarms: tuple[str, ...]


class ExperimentRunner:
    def __init__(self, aws: AwsCall, stack: GateStack, deadline: Deadline) -> None:
        self._aws = aws
        self._stack = stack
        self._deadline = deadline
        self._running_id = ""

    def prepare(self, spec: CaseSpec, context: TargetContext) -> PreparedExperiment:
        template_id, template = resolve_fis_template(self._aws, spec, context)
        installation = self._stack.installation
        require_own_target(template, spec, (context.stack_name, installation))
        prepared = PreparedExperiment(template_id, stop_alarm_names(template, installation))
        self.require_quiet_alarms(prepared)
        return prepared

    def require_quiet_alarms(self, prepared: PreparedExperiment) -> None:
        """Start only when every stop alarm is OK: FIS does not document what an alarm already firing does."""
        states: dict[str, str] = {}

        def judged() -> bool:
            states.update(self._stack.alarm_states(prepared.stop_alarms))
            return "INSUFFICIENT_DATA" not in states.values()

        try:
            self._deadline.wait_until(judged, (NEW_ALARM_LIMIT_SECONDS, "the stop alarms to have data"))
        except StepTimeout:
            pass
        problems = [f"{name} is {state}" for name, state in sorted(states.items()) if state != "OK"]
        if problems:
            raise InjectionGuardError(f"stop alarms are not OK: {', '.join(problems)}")

    def start(self, prepared: PreparedExperiment, spec: CaseSpec, context: TargetContext) -> None:
        token = f"{context.client_token}-{spec.case_id}".replace("_", "-")
        command = build_fis_start_command(prepared.template_id, spec, replace(context, client_token=token))
        try:
            started = self._aws(*command)
        except TimeoutError:
            # The same client token returns the experiment the lost answer belonged to, and starts no second one.
            started = self._aws(*command)
        self._running_id = str(started["experiment"]["id"])

    def finish(self, each_round: Callable[[], object]) -> str:
        """Wait for the experiment to complete and return the one resource it acted on."""
        checked: list[str] = []

        def ended() -> bool:
            each_round()
            checked[:] = self._resolved_targets()
            return self._status() in ENDED_EXPERIMENT_STATUSES

        self._deadline.wait_until(ended, (EXPERIMENT_LIMIT_SECONDS, "the experiment to end"))
        state = self._state()
        self._running_id = "" if state["status"] in ENDED_EXPERIMENT_STATUSES else self._running_id
        if state["status"] != "completed":
            raise ExperimentFailed(f"experiment {state['status']}: {state.get('reason', 'no reason given')}")
        if len(checked) != 1:
            raise ExperimentFailed(f"experiment resolved {len(checked)} targets instead of one")
        return checked[0]

    def stop_if_running(self) -> None:
        if not self._running_id:
            return
        if self._status() not in ENDED_EXPERIMENT_STATUSES:
            self._aws("fis", "stop-experiment", "--id", self._running_id)
            # Its own time: an experiment must be seen to stop even when the run's time is up.
            Deadline.after(self._deadline.clock, STOP_LIMIT_SECONDS).wait_until(
                lambda: self._status() in ENDED_EXPERIMENT_STATUSES, (STOP_LIMIT_SECONDS, "the experiment to stop"))
        self._running_id = ""

    def _state(self) -> dict[str, Any]:
        return self._aws("fis", "get-experiment", "--id", self._running_id)["experiment"]["state"]

    def _status(self) -> str:
        return str(self._state()["status"])

    def _resolved_targets(self) -> list[str]:
        command = ("fis", "list-experiment-resolved-targets", "--experiment-id", self._running_id)
        return [self._own_resource(item) for item in all_pages(self._aws, command, "resolvedTargets")]

    def _own_resource(self, target: dict[str, Any]) -> str:
        """The resolved resource's id, refused unless it is this install's own task or database."""
        installation = self._stack.installation
        values = [str(value) for value in (target.get("targetInformation") or {}).values()]
        own_tasks = [value for value in values if f":task/{installation.cluster_name}/" in value]
        own_database = [value for value in values if value.rsplit(":", 1)[-1] == installation.resources["Database"]]
        if not own_tasks and not own_database:
            raise InjectionGuardError("the experiment resolved a target outside this install")
        return (own_tasks or own_database)[0]
