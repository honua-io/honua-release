"""How each kind of case injects its fault, knows the install is restored, and proves what happened."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar

from launch_stack_aws import AwsCommandError

from .aws_calls import INSTALLER_UPDATE_SCRIPT
from .case_session import CaseSession, Harness, Recovery
from .cause_evidence import EvidenceSource, Fact
from .change_sets import ChangeSetRunner
from .experiments import ExperimentFailed, ExperimentRunner, PreparedExperiment
from .gate_stack import RELEASE_ERROR_ALARMS, as_utc
from .injectors import MISSING_WEBHOOK_SECRET, TargetContext, build_update_request
from .models import CaseSpec
from .recovery_clock import ACTION_END, TaskStop, task_stop_clock
from .service_api import LIVENESS_PATH
from .update_timeline import UpdateTimeline
from .waiting import StepTimeout

UPDATED = "UPDATE_COMPLETE"
ROLLED_BACK = "UPDATE_ROLLBACK_COMPLETE"
FIRST_ERROR_LIMIT_SECONDS = 1200.0
MIN_PROBES_PER_MINUTE = 3.0
ZONE_REPORT_LIMIT_SECONDS = 900.0
FROM_UPDATE_WITHOUT_MONITORING = "the start of the update, less the time CloudFormation watched its alarms afterwards"


def check(passed: bool, detail: str) -> dict[str, Any]:
    return {"executed": True, "passed": bool(passed), "detail": detail}


@dataclass
class Procedure:
    """One case's injection. A step that cannot be shown to have happened raises, which fails the case."""

    harness: Harness
    session: CaseSession
    context: TargetContext
    # Time for an entry nobody expects to show after the recovery.
    quiet_inbox_seconds: ClassVar[float] = 180.0
    # How often the case may be tried while its fault proves nothing, and the time another try must have.
    max_attempts: ClassVar[int] = 1
    retry_seconds: ClassVar[float] = 0.0
    # The run must have this much time left to start the case.
    minimum_seconds: ClassVar[float] = 900.0

    @property
    def spec(self) -> CaseSpec:
        return self.session.spec

    def prepare(self) -> None:
        """Checks and set-up that change nothing the case measures."""

    def inject(self) -> None:
        raise NotImplementedError

    def confirm_fault(self) -> None:
        """Wait until the fault has demonstrably happened."""

    def restored(self) -> bool:
        raise NotImplementedError

    @property
    def monitoring_seconds(self) -> float:
        """How much longer AWS may keep the stack busy after a change than the change itself takes."""
        return 0.0

    def judged_recovery(self, recovery: Recovery) -> tuple[float, dict[str, Any]]:
        """The recovery time held against the case's limit, and how it was measured where that needs saying."""
        return recovery.seconds, {}

    def gather_evidence(self) -> None:
        """Slow observations after the recovery, made while the probe and the inbox are still watched."""

    def checks(self) -> dict[str, dict[str, Any]]:
        return {}

    def check_groups(self) -> list[Callable[[], dict[str, dict[str, Any]]]]:
        """Checks that are made on their own, so that one that cannot be made takes no other with it."""
        return [self.checks]

    def inconclusive(self) -> str:
        """Why the fault proved nothing, although it happened; empty when it did what the case needs."""
        return ""

    def notes(self) -> dict[str, Any]:
        """What the summary keeps whatever the verdict is, also of a case that failed half-way."""
        return {}

    def learned_values(self) -> dict[str, tuple[str, ...]]:
        """What this fault produced, by the names the cause evidence uses."""
        return {}

    def logged_requests(self) -> tuple[str, ...]:
        """Correlation ids of the requests whose log lines the case needs besides those that report trouble."""
        return ()

    def evidence_reads(self) -> dict[EvidenceSource, Callable[[], list[Fact]]]:
        """Sources that only this kind of case has."""
        return {}

    def expected_refusal_windows(self) -> tuple[tuple[tuple[str, str], frozenset[str]], ...]:
        """UTC windows and AWS action names this case denies on purpose, excluded from run-wide refusal checks."""
        return ()

    def clean_up(self) -> None:
        """Undo what the procedure itself left behind."""


@dataclass
class ExperimentProcedure(Procedure):
    prepared: PreparedExperiment | None = None
    target: str = ""

    def __post_init__(self) -> None:
        self.experiments = ExperimentRunner(self.harness.aws, self.harness.stack, self.harness.deadline)

    def prepare(self) -> None:
        self.prepared = self.experiments.prepare(self.spec, self.context)

    def inject(self) -> None:
        if self.prepared is None:
            raise ExperimentFailed("the experiment was not prepared")
        self.experiments.require_quiet_alarms(self.prepared)
        self.note_state_before_fault()
        prepared = self.prepared
        self.session.start_fault(lambda: self.experiments.start(prepared, self.spec, self.context))

    def note_state_before_fault(self) -> None:
        """Read whatever the case later compares with, as late as possible."""

    def confirm_fault(self) -> None:
        self.target = self.experiments.finish(self.session.watch)

    def clean_up(self) -> None:
        self.experiments.stop_if_running()


@dataclass
class TaskKill(ExperimentProcedure):
    prior_tasks: frozenset[str] = frozenset()

    def note_state_before_fault(self) -> None:
        self.prior_tasks = frozenset(self.harness.stack.running_task_arns())

    def confirm_fault(self) -> None:
        """The task's ARN names its cluster but not its service, which only the service's own task list proves."""
        super().confirm_fault()
        if self.target not in self.prior_tasks:
            raise ExperimentFailed("the experiment hit a task that was not one of the service's own tasks")

    def restored(self) -> bool:
        """Needs a task that did not exist before the fault, because service counts lag behind a stopped task."""
        stack = self.harness.stack
        running = set(stack.running_task_arns())
        return self.target not in running and bool(running - self.prior_tasks) and not stack.health_problems()

    def learned_values(self) -> dict[str, tuple[str, ...]]:
        return {"stopped_task": (self.target,) if self.target else ()}

    def judged_recovery(self, recovery: Recovery) -> tuple[float, dict[str, Any]]:
        """The time AWS takes to start the experiment is not the product's; both times are kept."""
        clock = task_stop_clock(recovery, self.session.outage_tally.first_failure, self.task_stop())
        stopping, stopped = self._stop_times()
        return clock.judged_seconds, {
            "judgedFrom": clock.judged_from, "secondsSinceTaskStopped": clock.since_task_stopped,
            "secondsSinceExperimentRequested": clock.since_requested,
            "actionEndedAt": self.experiments.action_ended_at(), "taskStoppingAt": stopping, "taskStoppedAt": stopped}

    def task_stop(self) -> TaskStop:
        return TaskStop(self.experiments.action_ended_at(), ACTION_END)

    def _stop_times(self) -> tuple[Any, Any]:
        try:
            return self.harness.stack.stop_times(self.target)
        except (AwsCommandError, TimeoutError):
            # The task's own times only support the action's end time; no verdict rests on them.
            return None, None

    def checks(self) -> dict[str, dict[str, Any]]:
        service = self.harness.stack.service()
        running, desired = service["runningCount"], service["desiredCount"]
        return {"desired_count_restored": check(
            running == desired > 0, f"{running} of {desired} tasks run without the stopped one")}


@dataclass
class DatabaseFailover(ExperimentProcedure):
    primary_zone: str = ""
    zones_changed: bool = False
    liveness: list[Fact] = field(default_factory=list)

    def prepare(self) -> None:
        super().prepare()
        self.session.observers.append(self._sample_liveness)
        database = self.harness.stack.database()
        if database.get("MultiAZ") is not True:
            raise ExperimentFailed("the database has no standby to fail over to")
        self.primary_zone = database["AvailabilityZone"]

    def restored(self) -> bool:
        stack = self.harness.stack
        if self.session.fault is None:
            raise RuntimeError("the failover has not started")
        return bool(stack.completed_failovers(self.session.fault.utc)) and not stack.health_problems()

    def checks(self) -> dict[str, dict[str, Any]]:
        moved = self.zones_changed
        status = self.harness.stack.database()["DBInstanceStatus"]
        return {
            "database_available": check(status == "available", f"database is {status}"),
            "multi_az_failover_verified": check(moved, "primary and standby changed zones" if moved
                                                else "primary and standby did not change zones"),
        }

    def gather_evidence(self) -> None:
        """The reported zones may lag a completed failover by minutes, so they are awaited apart from recovery."""
        def changed() -> bool:
            database = self.harness.stack.database()
            return (database["AvailabilityZone"] != self.primary_zone
                    and database.get("SecondaryAvailabilityZone") == self.primary_zone)

        try:
            self.session.watch_until(changed, (ZONE_REPORT_LIMIT_SECONDS, "the reported zones to change"))
        except StepTimeout:
            return
        self.zones_changed = True

    def learned_values(self) -> dict[str, tuple[str, ...]]:
        fault = self.session.fault
        return {"database": (self.harness.stack.installation.resources["Database"],),
                "failover_message": tuple(self.harness.stack.completed_failovers(fault.utc)) if fault else ()}

    def evidence_reads(self) -> dict[EvidenceSource, Callable[[], list[Fact]]]:
        return {EvidenceSource.PROBE: lambda: self.liveness}

    def _sample_liveness(self) -> None:
        """From the fault to the recovery, in every round of the case."""
        if self.session.fault is not None and self.session.recovery is None:
            at = self.harness.clock.moment().utc
            self.liveness.append({"at": at, "status": str(self.harness.api.status_of(LIVENESS_PATH))})


@dataclass
class ChangeSetProcedure(Procedure):
    update: str = ""
    prior_task: str = ""
    overrides: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.changes = ChangeSetRunner(self.harness.aws, self.harness.stack, self.harness.deadline)
        self.timeline = UpdateTimeline(self.harness.stack, self.harness.clock)

    def prepare(self) -> None:
        self.prior_task = self.harness.stack.service()["taskDefinition"]
        request = build_update_request(self.spec, self.context, self.harness.stack.description())
        self.overrides = {
            item["ParameterKey"]: str(item["ParameterValue"])
            for item in request.parameters
            if "ParameterValue" in item
        }
        self.update = self.harness.aws.noting_refusal(
            INSTALLER_UPDATE_SCRIPT, lambda: self.harness.installer_update(request))
        self.changes.review(self.update)
        self.timeline.note_prior_tasks()
        self.session.observers.append(self.timeline.look_for_new_task)

    @property
    def monitoring_seconds(self) -> float:
        watch = self.changes.rollback_watch
        return watch.minutes * 60 if watch else 0.0

    def notes(self) -> dict[str, Any]:
        notes: dict[str, Any] = {}
        if watch := self.changes.rollback_watch:
            notes["rollbackTriggers"] = {"alarms": list(watch.alarms), "monitoringMinutes": watch.minutes}
        if self.changes.executed is not None:
            recovery = self.session.recovery
            notes["timeline"] = self.timeline.collect(self.changes.executed, recovery and recovery.recovered)
        return notes

    def inject(self) -> None:
        self.session.start_fault(lambda: self.changes.execute(self.update))

    def released_task(self) -> str:
        """The task definition this update released, or an empty string when none reached ECS."""
        released = {item["taskDefinition"] for item in self._deployments()} - {self.prior_task}
        if len(released) > 1:
            raise RuntimeError("another release ran during this update, so its outcome cannot be told apart")
        return next(iter(released), "")

    def clean_up(self) -> None:
        self.changes.discard_unexecuted()

    def _deployments(self) -> list[dict[str, Any]]:
        return self.harness.stack.released_deployments(self.injection_started)

    @property
    def injection_started(self) -> str:
        if self.session.fault is None:
            raise RuntimeError("the update has not started")
        return self.session.fault.utc


class CompletedUpdate(ChangeSetProcedure):
    """An update that stays. CloudFormation completes it only when the monitoring time is over."""

    # Ten minutes more than another case, for the installer's monitoring time.
    minimum_seconds: ClassVar[float] = 1500.0

    def restored(self) -> bool:
        stack = self.harness.stack
        return (self.changes.ended_as(UPDATED) and not stack.health_problems()
                and stack.service()["taskDefinition"] != self.prior_task)

    def judged_recovery(self, recovery: Recovery) -> tuple[float, dict[str, Any]]:
        """The monitoring time is the installer's choice, and the new release serves throughout it."""
        monitored = self._monitored_seconds()
        if monitored < self.monitoring_seconds:
            raise RuntimeError(f"the update completed {monitored:.0f} s after its release was deployed, "
                               f"but its alarms are to be watched for {self.monitoring_seconds:.0f} s")
        return recovery.seconds - self.monitoring_seconds, {
            "judgedFrom": FROM_UPDATE_WITHOUT_MONITORING, "secondsSinceUpdateStarted": recovery.seconds,
            "monitoredSeconds": round(monitored, 1)}

    def release_deployment(self) -> dict[str, Any] | None:
        """The one finished ECS deployment that brought the new release."""
        found = [item for item in self._deployments() if item["taskDefinition"] == self.released_task()]
        return found[0] if len(found) == 1 and found[0].get("finishedAt") else None

    def _monitored_seconds(self) -> float:
        """Measured, because a slow deployment alone can take longer than the monitoring time."""
        deployment = self.release_deployment()
        completed = self.harness.stack.update_completed_at(self.injection_started)
        if deployment is None or completed is None:
            raise RuntimeError("the time CloudFormation watched the update's alarms cannot be measured")
        return (completed - as_utc(deployment["finishedAt"])).total_seconds()


class GoodUpgrade(CompletedUpdate):
    def prepare(self) -> None:
        if (self.spec.injection.parameters["changeKind"] == "good_image"
                and self.context.good_image_uri.rpartition("@")[2] in self._running_digests()):
            raise RuntimeError("the install already runs the target image, so there is nothing to upgrade")
        super().prepare()

    def checks(self) -> dict[str, dict[str, Any]]:
        current = self.harness.stack.service()["taskDefinition"]
        released = bool(self.released_task()) and current == self.released_task()
        if self.spec.injection.parameters["changeKind"] == "good_image":
            on_target = self._running_digests() == {self.context.good_image_uri.rpartition("@")[2]}
            return {**self.availability(), "target_version_active": check(
                released and on_target, "every task runs the target image" if on_target else "tasks run another image")}
        mode = {item["ParameterKey"]: item.get("ParameterValue") for item in self.harness.stack.parameters()}
        on_target = mode.get("WatchdogMode") == "NotifyOnly"
        return {**self.availability(), "target_config_active": check(
            released and on_target, "every task runs the new configuration" if released else "no new release is active")}

    def availability(self) -> dict[str, dict[str, Any]]:
        """A planned upgrade may not interrupt the service, however quickly it comes back."""
        tally = self.session.outage_tally
        return {"stayed_available": check(
            tally.sent > 0 and tally.failed == 0,
            f"{tally.failed} of {tally.sent} writes failed during the change")}

    def _running_digests(self) -> set[str]:
        return {str(container.get("image")).rpartition("@")[2] for task in self.harness.stack.tasks()
                for container in task.get("containers") or [] if container.get("name") == "honua"}


class RolledBackRelease(ChangeSetProcedure):
    """A release that must be undone without anyone's help."""

    def confirm_fault(self) -> None:
        self.session.watch_until(lambda: bool(self.released_task()) or self._ended(),
                                 (FIRST_ERROR_LIMIT_SECONDS, "the bad release to reach ECS"))
        if not self.released_task():
            raise RuntimeError("the update ended before the bad release reached ECS")

    def restored(self) -> bool:
        return self._ended() and self._on_prior_task() and not self.harness.stack.health_problems()

    def checks(self) -> dict[str, dict[str, Any]]:
        released = self.released_task()
        problems = self.harness.stack.health_problems()
        on_prior = self._on_prior_task()
        prior_healthy = on_prior and not problems
        rolled_back = bool(released) and self._ended() and prior_healthy
        failure_detail = "; ".join([
            *([] if on_prior else ["the service does not run its previous task definition"]),
            *problems,
        ])
        return {
            "rollback_completed": check(
                rolled_back,
                "CloudFormation rolled the stack update back and restored the prior task definition"
                if rolled_back
                else failure_detail or "stack rollback did not complete",
            ),
            "prior_version_restored": check(
                prior_healthy,
                "the service runs its previous task definition"
                if prior_healthy
                else failure_detail,
            ),
        }

    def learned_values(self) -> dict[str, tuple[str, ...]]:
        digest = self.context.bad_image_uri.rpartition("@")[2]
        return {"missing_secret": (MISSING_WEBHOOK_SECRET,), "bad_image": (digest,) if digest else ()}

    def _ended(self) -> bool:
        return self.changes.ended_as(ROLLED_BACK)

    def _on_prior_task(self) -> bool:
        return self.harness.stack.service()["taskDefinition"] == self.prior_task


@dataclass
class BakeWindowRelease(RolledBackRelease):
    """A release that passes its health checks and serves errors, undone by alarms in its bake window."""

    update_started: str = ""
    alarms_clear: bool = False

    def prepare(self) -> None:
        stack = self.harness.stack
        self.alarms_clear = set(stack.alarm_states(stack.guarded_alarms()).values()) == {"OK"}
        super().prepare()

    def inject(self) -> None:
        self.update_started = self.harness.clock.moment().utc
        self.changes.execute(self.update)

    def confirm_fault(self) -> None:
        """The fault starts for users with the first error they are served, not with the update."""
        self.session.watch_until(lambda: self.session.tally.injected_errors > 0 or self._ended(),
                                 (FIRST_ERROR_LIMIT_SECONDS, "the bad release to serve its first error"))
        if not self.session.tally.injected_errors:
            raise RuntimeError("the update ended before the bad release served an error")
        self.session.mark_fault()

    @property
    def injection_started(self) -> str:
        return self.update_started

    def checks(self) -> dict[str, dict[str, Any]]:
        if self.session.recovery is None:
            raise RuntimeError("the bake window cannot be judged before the recovery")
        stack, tally = self.harness.stack, self.session.outage_tally
        fired = self._fired_alarms(self.session.recovery)
        rate = tally.sent / max(self.session.recovery.seconds / 60, 1)
        restored = self._ended() and self._on_prior_task()
        return {
            "pre_deploy_alarms_clear": check(self.alarms_clear, "deployment alarms were OK before the release"),
            "post_rollout_error_injected": check(
                tally.injected_errors > 0, f"{tally.injected_errors} probes met the injected error"),
            "synthetic_probe_active": check(
                rate >= MIN_PROBES_PER_MINUTE, f"{rate:.1f} probes per minute during the outage"),
            "alarm_fired_during_bake": check(bool(fired), f"release alarms fired {len(fired)} times before recovery"),
            "release_rolled_back": check(
                restored, f"the stack update was undone: {stack.rollback_reason(self.update_started)}"),
        }

    def learned_values(self) -> dict[str, tuple[str, ...]]:
        recovery = self.session.recovery
        fired = self._fired_alarms(recovery) if recovery else []
        return {**super().learned_values(), "fired_alarm": tuple(dict.fromkeys(name for name, _ in fired))}

    def _fired_alarms(self, recovery: Recovery) -> list[tuple[str, str]]:
        """Each time a release alarm went off between the first error and the recovery."""
        fault, recovered = as_utc(recovery.fault.utc), as_utc(recovery.recovered.utc)
        stack = self.harness.stack
        return [(name, at) for name in stack.installation.alarm_names(RELEASE_ERROR_ALARMS)
                for at in stack.alarm_times(name, self.update_started) if fault <= as_utc(at) <= recovered]
