"""The faults only a soak injects, and how a second fault joins one that has not healed yet."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar

from ..cause_evidence import EvidenceSource, Fact
from ..case_session import Recovery
from ..procedures import ROLLED_BACK, ChangeSetProcedure, DatabaseFailover, Procedure, check
from ..worker_job import WorkerKilledMidJob

STOP_REASON = "Honua soak: a fault injected on a disposable test install"
TASKS_STOPPED_LIMIT_SECONDS = 300.0
DATABASE_DOWN_LIMIT_SECONDS = 900.0
DATABASE_START_LIMIT_SECONDS = 1800.0
OVERLAP_NOTE = "secondFault"


@dataclass
class WorkerKilledMustFinish(WorkerKilledMidJob):
    """An import that ends cleanly but failed is lost work, which nobody but a person would start again."""

    def checks(self) -> dict[str, dict[str, Any]]:
        statuses = [job.status for job in self.jobs]
        return {**super().checks(), "interrupted_jobs_finished": check(
            bool(statuses) and set(statuses) == {"Completed"}, f"the imports ended {', '.join(statuses)}")}


@dataclass
class TasksStopped(Procedure):
    """Stops running tasks through ECS, all of them or only the first."""

    every_task: ClassVar[bool] = True
    stopped: frozenset[str] = frozenset()
    prior: frozenset[str] = frozenset()

    def inject(self) -> None:
        self.select_tasks()
        first, *others = sorted(self.stopped)
        self.session.start_fault(lambda: self._stop(first))
        for task in others:
            self._stop(task)

    def select_tasks(self) -> None:
        self.prior = frozenset(self.harness.stack.running_task_arns())
        if not self.prior:
            raise RuntimeError("no task runs, so there is none to stop")
        self.stopped = self.prior if self.every_task else frozenset({min(self.prior)})

    def stop_tasks(self) -> None:
        for task in sorted(self.stopped):
            self._stop(task)

    def _stop(self, task: str) -> None:
        self.harness.aws("ecs", "stop-task", "--cluster", self.harness.stack.installation.resources["Cluster"],
                         "--task", task, "--reason", STOP_REASON)

    def confirm_fault(self) -> None:
        self.session.watch_until(self._are_gone, (TASKS_STOPPED_LIMIT_SECONDS, "the stopped tasks to be gone"))

    def restored(self) -> bool:
        running = self.harness.stack.running_task_arns()
        return self._are_gone() and bool(running - self.prior) and not self.harness.stack.health_problems()

    def checks(self) -> dict[str, dict[str, Any]]:
        service = self.harness.stack.service()
        running, desired = service["runningCount"], service["desiredCount"]
        return {"desired_count_restored": check(
            running == desired > 0, f"{running} of {desired} tasks run without the {len(self.stopped)} stopped")}

    def _are_gone(self) -> bool:
        return not self.stopped & self.harness.stack.running_task_arns()


class OneTaskStopped(TasksStopped):
    every_task: ClassVar[bool] = False


@dataclass
class DatabaseStopped(Procedure):
    """Nothing in AWS starts a stopped database again, so only the installed watchdog can heal this."""

    # It may take ten minutes to stop and fifteen to start.
    minimum_seconds: ClassVar[float] = 3600.0

    def inject(self) -> None:
        self.session.start_fault(lambda: self.harness.aws(
            "rds", "stop-db-instance", "--db-instance-identifier", self._database))

    def confirm_fault(self) -> None:
        self.session.watch_until(lambda: self._status() not in ("available", "stopping"),
                                 (DATABASE_DOWN_LIMIT_SECONDS, "the database to be stopped"))

    def restored(self) -> bool:
        return not self.harness.stack.health_problems()

    def checks(self) -> dict[str, dict[str, Any]]:
        status = self._status()
        return {"database_available": check(status == "available", f"database is {status}")}

    def clean_up(self) -> None:
        """Start a database that nothing healed, so that the next fault meets a whole install."""
        if self.session.recovery is not None or self.session.fault is None:
            return
        self.harness.deadline.wait_until(lambda: self._status() != "stopping",
                                         (DATABASE_DOWN_LIMIT_SECONDS, "the database to finish stopping"))
        if self._status() == "stopped":
            self.harness.aws("rds", "start-db-instance", "--db-instance-identifier", self._database)
        self.harness.deadline.wait_until(lambda: self._status() == "available",
                                         (DATABASE_START_LIMIT_SECONDS, "the database to start"))

    @property
    def _database(self) -> str:
        return self.harness.stack.installation.resources["Database"]

    def _status(self) -> str:
        return str(self.harness.stack.database().get("DBInstanceStatus"))


def is_felt(primary: Procedure) -> bool:
    """Whether the first fault still has its effect. The install's health does not tell, because the second fault breaks
    it as well; a write does, because a task that was told to stop a moment ago still answers."""
    if isinstance(primary, ChangeSetProcedure):
        return not primary.changes.ended_as(ROLLED_BACK)
    if isinstance(primary, DatabaseFailover):
        return not primary.session.watch()
    raise TypeError(f"nothing tells when {type(primary).__name__} has healed, so no fault can overlap it")


@dataclass
class OverlappingFaults(Procedure):
    """A fault that has demonstrably happened, and a task stopped before the install has healed from it."""

    primary_type: ClassVar[type[Procedure]]
    primary: Procedure = field(init=False)
    second: OneTaskStopped = field(init=False)
    second_at: float = 0.0
    felt_before_at: float | None = None
    # When the first fault was still felt after the second had come; None unless it was felt before that as well.
    both_at: float | None = None

    def __post_init__(self) -> None:
        self.primary = self.primary_type(self.harness, self.session, self.context)
        self.second = OneTaskStopped(self.harness, self.session, self.context)
        self.quiet_inbox_seconds = self.primary.quiet_inbox_seconds

    def prepare(self) -> None:
        self.primary.prepare()

    def inject(self) -> None:
        self.primary.inject()

    def confirm_fault(self) -> None:
        """The recovery counts from the first fault. The injection ends with the second, which is no operator's help."""
        self.primary.confirm_fault()
        self.second.select_tasks()
        was_felt = is_felt(self.primary)
        self.felt_before_at = self._seconds_since_first() if was_felt else None
        self.second.stop_tasks()
        self.second_at = self._seconds_since_first()
        if was_felt and is_felt(self.primary):
            self.both_at = self._seconds_since_first()
        self.session.injected = self.harness.clock.moment()

    def _seconds_since_first(self) -> float:
        if self.session.fault is None:
            raise RuntimeError("the first fault has not started")
        return round(self.harness.clock.monotonic() - self.session.fault.monotonic, 1)

    def restored(self) -> bool:
        return self.primary.restored() and self.second.restored()

    @property
    def monitoring_seconds(self) -> float:
        return self.primary.monitoring_seconds

    def judged_recovery(self, recovery: Recovery) -> tuple[float, dict[str, Any]]:
        return self.primary.judged_recovery(recovery)

    def gather_evidence(self) -> None:
        self.primary.gather_evidence()

    def check_groups(self) -> list[Callable[[], dict[str, dict[str, Any]]]]:
        return [self.primary.checks, self.second.checks]

    def inconclusive(self) -> str:
        return self.primary.inconclusive()

    def notes(self) -> dict[str, Any]:
        return {**self.primary.notes(), OVERLAP_NOTE: {
            "kind": "one task stopped", "tasks": len(self.second.stopped), "secondsSinceFirst": self.second_at,
            "firstFeltBeforeAtSeconds": self.felt_before_at, "firstStillFeltAtSeconds": self.both_at}}

    def learned_values(self) -> dict[str, tuple[str, ...]]:
        return self.primary.learned_values()

    def logged_requests(self) -> tuple[str, ...]:
        return self.primary.logged_requests()

    def evidence_reads(self) -> dict[EvidenceSource, Callable[[], list[Fact]]]:
        return self.primary.evidence_reads()

    def clean_up(self) -> None:
        self.primary.clean_up()


def overlapped(primary: type[Procedure]) -> type[Procedure]:
    return type(f"Overlapped{primary.__name__}", (OverlappingFaults,), {
        "primary_type": primary, "minimum_seconds": primary.minimum_seconds})
