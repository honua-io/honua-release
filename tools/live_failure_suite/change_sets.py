"""Updates the test stack through a change set and reports how the update ended."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .aws_calls import AwsCall
from .gate_stack import RELEASE_ERROR_ALARMS, SETTLED_STACK_STATUSES, GateStack
from .injectors import STACK_ID_RE, InjectionGuardError, TargetContext, build_update_request
from .installer_update import UpdateRequest
from .models import INSTALL_LOGICAL_ID, CaseSpec
from .waiting import Deadline, Moment

CHANGE_SET_LIMIT_SECONDS = 300.0
FAILED_UPDATE_SUFFIX = "_FAILED"
ALARM_TRIGGER_TYPE = "AWS::CloudWatch::Alarm"

InstallerUpdate = Callable[[UpdateRequest], str]


@dataclass(frozen=True)
class RollbackWatch:
    """What makes CloudFormation undo an update: these alarms, until so many minutes after it deployed."""

    alarms: tuple[str, ...]
    minutes: int


def alarm_arns(stack: GateStack, names: tuple[str, ...]) -> tuple[str, ...]:
    match = STACK_ID_RE.fullmatch(stack.installation.stack_id)
    if match is None:
        raise InjectionGuardError("the test stack id is not a CloudFormation stack ARN")
    partition, region, account, _ = match.groups()
    return tuple(f"arn:{partition}:cloudwatch:{region}:{account}:alarm:{name}" for name in names)


def installer_rollback_watch(stack: GateStack, change_set: dict[str, Any]) -> RollbackWatch:
    """Read back what the installer's script chose, and refuse an update no release error alarm can undo."""
    names = stack.installation.alarm_names(RELEASE_ERROR_ALARMS)
    if len(names) != len(RELEASE_ERROR_ALARMS):
        raise InjectionGuardError(f"the install lacks one of the alarms {', '.join(RELEASE_ERROR_ALARMS)}")
    configuration = change_set.get("RollbackConfiguration") or {}
    triggers = [(item.get("Type"), item.get("Arn")) for item in configuration.get("RollbackTriggers") or []]
    if not triggers:
        raise InjectionGuardError("the installer's update script set no rollback triggers")
    if sorted(triggers, key=str) != sorted((ALARM_TRIGGER_TYPE, arn) for arn in alarm_arns(stack, names)):
        raise InjectionGuardError("the installer's rollback triggers are not the install's release error alarms")
    minutes = configuration.get("MonitoringTimeInMinutes") or 0
    if minutes <= 0:
        raise InjectionGuardError("the installer's rollback triggers have no monitoring time after the update")
    return RollbackWatch(RELEASE_ERROR_ALARMS, minutes)


class ChangeSetRunner:
    def __init__(self, aws: AwsCall, stack: GateStack, deadline: Deadline, installer_update: InstallerUpdate) -> None:
        self._aws = aws
        self._stack = stack
        self._deadline = deadline
        self._installer_update = installer_update
        self._pending = ""
        self._updated_before = ""
        self.executed: Moment | None = None
        self.rollback_watch: RollbackWatch | None = None

    def prepare(self, spec: CaseSpec, context: TargetContext) -> str:
        """Let the installer's script create the change set and return its name.

        Refuses one that does more than update the install in place, or that CloudFormation would not watch.
        """
        name = self._installer_update(build_update_request(spec, context, self._stack.description()))
        self._pending = name
        self._deadline.wait_until(lambda: self._created(name), (CHANGE_SET_LIMIT_SECONDS, "the change set"))
        described = self._describe(name)
        changes = [item.get("ResourceChange") or {} for item in described.get("Changes") or []]
        scope = [(item.get("LogicalResourceId"), item.get("Action")) for item in changes]
        if (described.get("NextToken") or scope != [(INSTALL_LOGICAL_ID, "Modify")]
                or changes[0].get("Replacement") != "False"):
            raise InjectionGuardError("the change set does more than update the install in place")
        self.rollback_watch = installer_rollback_watch(self._stack, described)
        return name

    def execute(self, name: str) -> None:
        self._updated_before = self._stack.last_updated()
        requested = self._deadline.clock.moment()
        self._aws("cloudformation", "execute-change-set", "--stack-name", self._stack.installation.stack_id,
                  "--change-set-name", name, "--no-disable-rollback")
        self.executed = requested
        self._pending = ""

    def discard_unexecuted(self) -> None:
        if self._pending:
            self._aws("cloudformation", "delete-change-set", "--stack-name", self._stack.installation.stack_id,
                      "--change-set-name", self._pending)
            self._pending = ""

    def ended_as(self, expected_status: str) -> bool:
        """Whether the update ended as expected; an update that ended any other way raises."""
        if self._stack.last_updated() == self._updated_before:
            return False
        status = self._stack.stack_status()
        if status == expected_status:
            return True
        if status in SETTLED_STACK_STATUSES or status.endswith(FAILED_UPDATE_SUFFIX):
            raise RuntimeError(f"the stack update ended {status}, expected {expected_status}")
        return False

    def _describe(self, name: str) -> dict:
        return self._aws("cloudformation", "describe-change-set", "--stack-name",
                         self._stack.installation.stack_id, "--change-set-name", name)

    def _created(self, name: str) -> bool:
        change_set = self._describe(name)
        if change_set.get("Status") == "FAILED":
            raise RuntimeError(f"the change set failed: {change_set.get('StatusReason', 'no reason given')}")
        return change_set.get("Status") == "CREATE_COMPLETE"
