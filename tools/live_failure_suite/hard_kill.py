"""Kills the server without warning while it runs an import, and proves that another task finishes the import.

The server gets no chance to hand its job back: its lease has to expire before another task may take it."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any

from .assertions import parse_utc
from .aws_calls import AwsCall, all_pages
from .fault_agent import SERVER_CONTAINER
from .procedures import check
from .recovery_clock import STOP_SEEN_BY_ECS, TaskStop, readable_time
from .waiting import StepTimeout
from .worker_job import (
    EXPERIMENT_START_SECONDS, MEASURED_ROWS_PER_SECOND, ROWS_MARGIN, ImportJob, WorkerKilledMidJob, diagnostics_of,
    worker_of)

# The kill ends the server at once, so an import only has to outlast the start of the experiment.
KILL_JOB_ROWS = int(round(MEASURED_ROWS_PER_SECOND * EXPERIMENT_START_SECONDS * ROWS_MARGIN, -4))
# The agent downloads packages before it registers, within the life of its activation.
AGENT_READY_LIMIT_SECONDS = 900.0
STOP_FACTS_LIMIT_SECONDS = 300.0
REMOVAL_LIMIT_SECONDS = 300.0
# The server's own word for an attempt that ended because its worker was gone.
WORKER_LOST_PHASE = "worker-lost"
# The agent asks for a minute less, because its own clock sets the end and the clock of AWS the start.
LONGEST_ACTIVATION_SECONDS = 600
KILLED_STOP_CODE = "EssentialContainerExited"
KILLED_EXIT_CODE = 137
TASK_TAG = "ECS_TASK_ARN"


@dataclass(frozen=True)
class Registrations:
    """What the agents have registered with Systems Manager."""

    aws: AwsCall

    def is_online(self, task: str) -> bool:
        """Whether the agent of a task can receive a command now."""
        return any(node.get("PingStatus") == "Online" for node in self._nodes(task))

    def left(self, task: str) -> list[str]:
        """The registration and the activation of a task that has stopped."""
        return [f"managed node {node['InstanceId']}" for node in self._nodes(task)] + [
            f"activation {item['ActivationId']}" for item in self._activations(task)]

    def too_wide(self, task: str) -> list[str]:
        """Why an activation could register more than its own task; no permission can limit this."""
        activations = self._activations(task)
        return [] if activations and all(map(_registers_one_node_soon, activations)) else [
            f"the activation of task {task} is missing, or allows more than one node or more than "
            f"{LONGEST_ACTIVATION_SECONDS // 60} minutes"]

    def _activations(self, task: str) -> list[dict[str, Any]]:
        return [item for item in all_pages(self.aws, ("ssm", "describe-activations"), "ActivationList")
                if {"Key": TASK_TAG, "Value": task} in (item.get("Tags") or [])]

    def _nodes(self, task: str) -> list[dict[str, Any]]:
        filters = json.dumps([{"Key": f"tag:{TASK_TAG}", "Values": [task]}])
        return all_pages(self.aws, ("ssm", "describe-instance-information", "--filters", filters), "InstanceInformationList")


def _registers_one_node_soon(activation: dict[str, Any]) -> bool:
    created, expires = (parse_utc(str(activation.get(name))) for name in ("CreatedDate", "ExpirationDate"))
    return bool(activation.get("RegistrationLimit") == 1 and created and expires
                and 0 < (expires - created).total_seconds() <= LONGEST_ACTIVATION_SECONDS)


def kill_problems(task: dict[str, Any]) -> list[str]:
    """Why a stopped task does not show that its server was killed without warning, in the words of ECS."""
    servers = [item for item in task.get("containers") or [] if item.get("name") == SERVER_CONTAINER]
    if len(servers) != 1:
        return [f"the task reports {len(servers)} containers named {SERVER_CONTAINER}"]
    problems, reason = [], servers[0].get("reason") or ""
    if task.get("stopCode") != KILLED_STOP_CODE:
        problems.append(f"the task stopped with {task.get('stopCode') or 'no code'}, not {KILLED_STOP_CODE}")
    if servers[0].get("exitCode") != KILLED_EXIT_CODE:
        problems.append(f"the server ended with exit code {servers[0].get('exitCode')}, not {KILLED_EXIT_CODE}")
    if "memory" in reason.lower():
        problems.append(f"the server ran out of memory: {reason}")
    return problems


@dataclass
class WorkerKilledWithoutWarning(WorkerKilledMidJob):
    """The import must finish: nobody but a person would start a failed one again."""

    stopped: dict[str, Any] = field(default_factory=dict)
    left_behind: list[str] = field(default_factory=list)
    workers: dict[str, str] = field(default_factory=dict)
    loss_events: list[dict[str, Any] | None] = field(default_factory=list)

    def __post_init__(self) -> None:
        super().__post_init__()
        self.registrations = Registrations(self.harness.aws)

    @property
    def first_rows(self) -> int:
        return KILL_JOB_ROWS

    def prepare(self) -> None:
        self.harness.deadline.wait_until(
            self._every_agent_is_ready, (AGENT_READY_LIMIT_SECONDS, "the agent of every task to register"))
        problems = [text for task in self.harness.stack.running_task_arns() for text in self.registrations.too_wide(task)]
        if problems:
            raise RuntimeError("; ".join(problems))
        super().prepare()

    def _every_agent_is_ready(self) -> bool:
        running = self.harness.stack.running_task_arns()
        return bool(running) and all(self.registrations.is_online(task) for task in running)

    def note_state_before_fault(self) -> None:
        """A worker's name does not tell its task, so the names are read while each import still runs on its first one."""
        super().note_state_before_fault()
        self.workers = {job.job_id: (diagnostics_of(self.harness.api, job).get("worker") or {}).get("claimedBy", "")
                        for job in self.jobs}

    def restored(self) -> bool:
        """A job that another task has only taken over is not recovered yet: the time limit is that of the job."""
        return super().restored() and all(job.is_over for job in self.on_stopped_task)

    def confirm_fault(self) -> None:
        super().confirm_fault()
        self.session.watch_until(self._has_stopped, (STOP_FACTS_LIMIT_SECONDS, "the killed task to be gone"))
        problems = kill_problems(self.stopped)
        if problems:
            raise RuntimeError(f"the server was not killed without warning: {'; '.join(problems)}")

    def _has_stopped(self) -> bool:
        self.stopped = self.harness.stack.task(self.target)
        return self.stopped.get("lastStatus") == "STOPPED"

    def task_stop(self) -> TaskStop:
        """AWS can report the end of the action long after the kill, because the agent that answers it dies with the task."""
        return TaskStop(self.stopped.get("stoppingAt"), STOP_SEEN_BY_ECS)

    def gather_evidence(self) -> None:
        super().gather_evidence()
        self.loss_events = [
            self._loss_event(job) for job in self.on_stopped_task if not self._ended_uninterrupted(job)]
        try:
            self.session.watch_until(self._agent_is_gone, (REMOVAL_LIMIT_SECONDS, "the killed task's registration to be gone"))
        except StepTimeout:
            return

    def _loss_event(self, job: ImportJob) -> dict[str, Any] | None:
        """The event of this kill, and not of another worker or an earlier loss."""
        killed_at, killed = readable_time(self.stopped.get("stoppingAt")), self.workers.get(job.job_id)
        for event in diagnostics_of(self.harness.api, job)["events"]["items"]:
            lost_at = readable_time(event.get("timestamp"))
            if (event.get("phase") == WORKER_LOST_PHASE and killed and worker_of(event) == killed
                    and killed_at and lost_at and lost_at >= killed_at):
                return event
        return None

    def _agent_is_gone(self) -> bool:
        self.left_behind = self.registrations.left(self.target)
        return not self.left_behind

    def checks(self) -> dict[str, dict[str, Any]]:
        unfinished = [job.status for job in self.on_stopped_task if job.status != "Completed"]
        return {
            **super().checks(),
            "interrupted_jobs_finished": check(
                bool(self.on_stopped_task) and not unfinished,
                f"{len(self.on_stopped_task) - len(unfinished)} of {len(self.on_stopped_task)} interrupted imports finished"),
            "worker_loss_recorded": check(
                all(self.loss_events),
                f"{sum(map(bool, self.loss_events))} of {len(self.loss_events)} interrupted imports "
                "have an event that an operator can read about the killed worker"),
            "agent_registration_removed": check(
                not self.left_behind, f"left behind: {', '.join(self.left_behind)}" if self.left_behind
                else "the killed task left no registration and no activation")}

    def notes(self) -> dict[str, Any]:
        return {**super().notes(), "experimentId": self.experiments.last_id, "stoppedTask": {
            "stopCode": self.stopped.get("stopCode"), "stoppedReason": self.stopped.get("stoppedReason"),
            "containers": [{key: item.get(key) for key in ("name", "exitCode", "reason")}
                           for item in self.stopped.get("containers") or []]}}
