"""Updates the test stack through a change set and reports how the update ended."""

from __future__ import annotations

from dataclasses import replace

from .aws_calls import AwsCall
from .gate_stack import SETTLED_STACK_STATUSES, GateStack
from .injectors import (
    ChangeSetRequest,
    InjectionGuardError,
    NO_ROLLBACK_TRIGGERS,
    RollbackTriggers,
    STACK_ID_RE,
    TargetContext,
    build_create_change_set_command,
)
from .models import INSTALL_LOGICAL_ID, CaseSpec
from .waiting import Deadline, Moment

CHANGE_SET_LIMIT_SECONDS = 300.0
FAILED_UPDATE_SUFFIX = "_FAILED"


def alarm_arns(stack: GateStack, names: tuple[str, ...]) -> tuple[str, ...]:
    match = STACK_ID_RE.fullmatch(stack.installation.stack_id)
    if match is None:
        raise InjectionGuardError("the test stack id is not a CloudFormation stack ARN")
    partition, region, account, _ = match.groups()
    return tuple(f"arn:{partition}:cloudwatch:{region}:{account}:alarm:{name}" for name in names)


class ChangeSetRunner:
    def __init__(self, aws: AwsCall, stack: GateStack, deadline: Deadline) -> None:
        self._aws = aws
        self._stack = stack
        self._deadline = deadline
        self._pending = ""
        self._updated_before = ""
        self.executed: Moment | None = None

    def prepare(
        self, spec: CaseSpec, context: TargetContext, rollback: RollbackTriggers = NO_ROLLBACK_TRIGGERS,
    ) -> str:
        """Create the change set and return its name; refuse one that does more than update the install in place."""
        name = f"live-failure-{spec.case_id}-{context.client_token}".replace("_", "-")
        current = replace(context, existing_parameters=self._stack.parameters(),
                          stack_id=self._stack.installation.stack_id)
        self._pending = name
        self._aws(*build_create_change_set_command(spec, current, ChangeSetRequest(name, rollback)))
        self._deadline.wait_until(lambda: self._created(name), (CHANGE_SET_LIMIT_SECONDS, "the change set"))
        described = self._describe(name)
        changes = [item.get("ResourceChange") or {} for item in described.get("Changes") or []]
        scope = [(item.get("LogicalResourceId"), item.get("Action")) for item in changes]
        if (described.get("NextToken") or scope != [(INSTALL_LOGICAL_ID, "Modify")]
                or changes[0].get("Replacement") != "False"):
            raise InjectionGuardError("the change set does more than update the install in place")
        return name

    def execute(self, name: str) -> None:
        self._updated_before = self._stack.last_updated()
        requested = self._deadline.clock.moment()
        self._aws("cloudformation", "execute-change-set", "--stack-name", self._stack.installation.stack_id,
                  "--change-set-name", name)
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
