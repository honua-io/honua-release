"""Runs one FIS experiment against the test install, and stops it when anything is out of order."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import re
from typing import Any, Callable, Sequence

from launch_stack_aws import AwsCommandError

from .aws_calls import AwsCall, all_pages
from .gate_stack import GateStack, Installation
from .injectors import ONE_TASK_ACTIONS, InjectionGuardError, TargetContext, build_fis_start_command, resolve_fis_template
from .models import CaseSpec
from .waiting import Deadline, StepTimeout

COMPLETED = "completed"
ENDED_EXPERIMENT_STATUSES = frozenset({COMPLETED, "stopped", "failed", "cancelled"})
UNSUCCESSFUL_EXPERIMENT_STATUSES = ENDED_EXPERIMENT_STATUSES - {COMPLETED}
STARTING_EXPERIMENT_STATUSES = frozenset({"pending", "initiating"})
# AWS refuses to list the targets of an experiment that has not resolved them yet with a bad-request error.
UNRESOLVED_TARGETS_CODES = frozenset({"ValidationException", "BadRequestException"})
START_LIMIT_SECONDS = 180.0
TARGET_FORM_CHARACTERS = 300
ARN_RE = re.compile(r'arn:[\w-]*:([\w-]*):[\w-]*:\d*:([\w-]*)([^\s"]*)')
EXPERIMENT_LIMIT_SECONDS = 600.0
NEW_ALARM_LIMIT_SECONDS = 600.0
STOP_LIMIT_SECONDS = 180.0
TARGET_TYPES = {**dict.fromkeys(ONE_TASK_ACTIONS, "aws:ecs:task"), "aws:rds:reboot-db-instances": "aws:rds:db"}
STOP_ALARM_SOURCE = "aws:cloudwatch:alarm"
SERVICE_STOP_ALARMS = ("OpsAlarmNoHealthyTargets", "OpsAlarmTarget5xx")


class ExperimentFailed(RuntimeError):
    """The experiment did not run to completion against the intended target."""


def _expected_filters(spec: CaseSpec, installation: Installation) -> dict[str, list[str]]:
    if spec.injection.action_id in ONE_TASK_ACTIONS:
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


def target_form(target: dict[str, Any]) -> str:
    """A resolved target as AWS returned it, with each ARN reduced to its service, resource type and depth."""
    # Imported here because the redaction imports this package.
    from gate_stack_evidence import redacted_text

    def arn_form(match: re.Match[str]) -> str:
        service, resource_type, path = match.groups()
        return f"<{service} {resource_type}{re.sub('[^:/]+', '*', path)}>"

    text = ARN_RE.sub(arn_form, json.dumps(target, sort_keys=True))
    return redacted_text(text)[:TARGET_FORM_CHARACTERS]


class ExperimentRunner:
    def __init__(self, aws: AwsCall, stack: GateStack, deadline: Deadline) -> None:
        self._aws = aws
        self._stack = stack
        self._deadline = deadline
        self._running_id = ""
        self.last_id = ""
        self._started_at = 0.0
        self._last_state: dict[str, Any] = {}
        self._actions: dict[str, dict[str, Any]] = {}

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
            started = self._start_again(command)
        self._running_id = self.last_id = str(started["experiment"]["id"])
        self._started_at = self._deadline.clock.monotonic()
        self._last_state, self._actions = {}, {}

    def _start_again(self, command: Sequence[str]) -> dict[str, Any]:
        """A refusal of this call does not say that the lost one started nothing."""
        try:
            return self._aws(*command)
        except AwsCommandError as error:
            raise ExperimentFailed(f"{error}; the answer to an earlier start was lost") from error

    def finish(self, each_round: Callable[[], object]) -> str:
        """Wait for the experiment to complete and return the one resource it acted on.

        The template's action begins as soon as AWS has resolved the targets, so this records what was hit. What can
        be hit is settled before the start, by the checks on the template and by the experiment role.
        """
        try:
            targets = self._watch_to_the_end(each_round)
        except (AwsCommandError, InjectionGuardError, StepTimeout, TimeoutError) as error:
            status = self._last_state.get("status", "in an unknown state")
            elapsed = self._deadline.clock.monotonic() - self._started_at
            raise ExperimentFailed(f"{error}; the experiment was {status} {elapsed:.0f} s after its start") from error
        self._running_id = ""
        if self._last_state["status"] != COMPLETED:
            reason = self._last_state.get("reason", "no reason given")
            raise ExperimentFailed(f"experiment {self._last_state['status']}: {reason}")
        if len(targets) != 1:
            raise ExperimentFailed(f"experiment resolved {len(targets)} targets instead of one")
        return targets[0]

    def action_ended_at(self) -> Any:
        """When the experiment's one action ended, as AWS reported it, or None when it did not say."""
        actions = list(self._actions.values())
        return actions[0].get("endTime") if len(actions) == 1 else None

    def _watch_to_the_end(self, each_round: Callable[[], object]) -> list[str]:
        targets: list[str] = []

        def has_started() -> bool:
            each_round()
            return self._read_targets(targets)

        def has_ended() -> bool:
            return self._was_over() or (has_started() and self._was_over())

        self._deadline.wait_until(has_started, (START_LIMIT_SECONDS, "the experiment to start"))
        self._deadline.wait_until(has_ended, (EXPERIMENT_LIMIT_SECONDS, "the experiment to end"))
        return targets

    def _read_targets(self, targets: list[str]) -> bool:
        """Read the state and then the targets; false while AWS is still resolving them."""
        status = self._status()
        if status in STARTING_EXPERIMENT_STATUSES:
            return False
        if status in UNSUCCESSFUL_EXPERIMENT_STATUSES:
            return True
        try:
            targets[:] = self._resolved_targets()
        except AwsCommandError as error:
            if error.error_code not in UNRESOLVED_TARGETS_CODES:
                raise
            status = self._status()
            if status in STARTING_EXPERIMENT_STATUSES:
                return False
            if status not in UNSUCCESSFUL_EXPERIMENT_STATUSES:
                raise
        return True

    def stop_if_running(self) -> None:
        if not self._running_id:
            return
        if not self._is_known_to_be_over():
            self._aws("fis", "stop-experiment", "--id", self._running_id)
            # Its own time: an experiment must be seen to stop even when the run's time is up.
            Deadline.after(self._deadline.clock, STOP_LIMIT_SECONDS).wait_until(
                lambda: self._status() in ENDED_EXPERIMENT_STATUSES, (STOP_LIMIT_SECONDS, "the experiment to stop"))
        self._running_id = ""

    def _is_known_to_be_over(self) -> bool:
        """An experiment whose state cannot be read may still be running."""
        try:
            return self._status() in ENDED_EXPERIMENT_STATUSES
        except (AwsCommandError, TimeoutError):
            return False

    def _was_over(self) -> bool:
        return self._last_state["status"] in ENDED_EXPERIMENT_STATUSES

    def _status(self) -> str:
        experiment = self._aws("fis", "get-experiment", "--id", self._running_id)["experiment"]
        self._last_state, self._actions = experiment["state"], experiment.get("actions") or {}
        return str(self._last_state["status"])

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
            raise InjectionGuardError(
                f"the experiment resolved a target that is not known to be this install's: {target_form(target)}")
        return (own_tasks or own_database)[0]
