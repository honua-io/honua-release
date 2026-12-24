"""Runs the planned cases one after another against the test install and always cleans up."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Sequence

from .assertions import DataProbe, redact_value
from .case_evidence import CaseEvidence
from .case_session import CaseSession, Harness
from .cause_evidence import LOG_ACCESS, EvidenceSource
from .credential_rotation import CredentialRotation
from .evaluator import evaluate_case
from .evidence_reads import read_source, with_one_retry
from .injectors import TargetContext, verify_target_before_injection
from .models import CaseObservation, CaseResult, CaseSpec, OutcomeStatus
from .procedures import BakeWindowRelease, DatabaseFailover, GoodUpgrade, Procedure, RolledBackRelease, TaskKill
from .server_log import LOG_GROUP_RESOURCE, REFUSED_ACTIONS, ServerLog, refused_actions, repeated_write_refusals
from .service_api import ServiceError
from .waiting import Clock, Deadline
from .worker_job import WorkerKilledMidJob

HEALTHY_LIMIT_SECONDS = 1200.0
# Kept back from the run's time for its last clean-up.
CLEAN_UP_RESERVE_SECONDS = 600.0
# Replacing one task between cases is normal; a longer gap is an outage no case measures.
GAP_LIMIT_SECONDS = 300.0

PROCEDURES: dict[str, type[Procedure]] = {
    "ecs_task_kill": TaskKill,
    "database_failover": DatabaseFailover,
    "worker_killed_mid_job": WorkerKilledMidJob,
    "bad_config_push": RolledBackRelease,
    "bad_image_deploy": RolledBackRelease,
    "expired_credential": CredentialRotation,
    "bake_time_synthetic_probe": BakeWindowRelease,
    "upgrade_good_image": GoodUpgrade,
    "upgrade_bad_image": RolledBackRelease,
    "upgrade_good_config": GoodUpgrade,
    "upgrade_bad_config": RolledBackRelease,
}


@dataclass
class SuiteRun:
    observations: dict[str, CaseObservation] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    # How often AWS refused the server each action during the run, or why that is not known.
    refused_actions: dict[str, Any] = field(default_factory=dict)


def describe(error: BaseException) -> str:
    return str(redact_value(f"{type(error).__name__}: {error}"))


class CaseRunner:
    def __init__(self, harness: Harness, spec: CaseSpec, context: TargetContext) -> None:
        self._harness = harness
        self._context = context
        probe = DataProbe(f"{spec.case_id}-{context.client_token}", harness.layer.transport())
        self._session = CaseSession(harness, spec, probe)
        self._procedure = PROCEDURES[spec.case_id](harness, self._session, context)

    def run(self) -> CaseObservation:
        """Observe the case; anything that goes wrong, clean-up included, becomes the observation's error."""
        observation, problems = self._unmeasured(), []
        try:
            self._inject()
            observation = self._measure()
        # Any failure is a red case; the next line still has to undo what the case did.
        except Exception as error:  # noqa: BLE001
            observation = self._unmeasured()
            problems.append(describe(error))
        notes = self._notes()
        evidence, uncollected = self._cause_evidence()
        problems += uncollected + self._clean_up()
        return replace(observation, error="; ".join(problems), notes=notes, cause_evidence=evidence)

    def _inject(self) -> None:
        verify_target_before_injection(self._harness.aws, self._session.spec, self._context)
        self._procedure.prepare()
        problems = self._harness.stack.health_problems() + self._harness.stack.alarm_problems()
        if problems:
            raise RuntimeError(f"nothing was injected, because the install is not healthy: {'; '.join(problems)}")
        self._session.write_baseline()
        self._procedure.inject()
        self._session.injected = self._harness.clock.moment()
        self._procedure.confirm_fault()

    def _measure(self) -> CaseObservation:
        recovery = self._session.wait_for_recovery(self._procedure.restored, self._procedure.monitoring_seconds)
        actions = self._session.operator_actions(recovery)
        self._procedure.gather_evidence()
        self._session.settle_inbox(self._procedure.quiet_inbox_seconds)
        self._session.require_lasting_recovery()
        probe = self._session.verify_probe()
        judged_seconds, clock = self._procedure.judged_recovery(recovery)
        return replace(
            self._unmeasured(),
            recovery_seconds=judged_seconds,
            recovery_clock=clock,
            data_probe=probe,
            operator_actions=len(actions),
            ops_inbox_entries=self._session.judged_inbox_kinds(),
            extra_checks=self._procedure.checks(),
            inconclusive=self._procedure.inconclusive(),
            ended_at=self._harness.clock.moment().utc,
        )

    def _unmeasured(self) -> CaseObservation:
        fault = self._session.fault
        return CaseObservation(
            case_id=self._session.spec.case_id,
            executed=self._session.injected is not None,
            stack_name=self._context.stack_name,
            started_at=fault.utc if fault else "",
            ended_at=self._harness.clock.moment().utc,
        )

    def _notes(self) -> dict[str, Any]:
        try:
            return self._procedure.notes()
        except Exception as error:  # noqa: BLE001
            return {"notCollected": describe(error)}

    def _cause_evidence(self) -> tuple[list[dict[str, Any]] | None, list[str]]:
        """Read before the clean-up and also for a failed case, because ECS soon forgets its stopped tasks."""
        if self._session.fault is None:
            return None, []
        try:
            return CaseEvidence(self._harness, self._session, self._procedure).collect(self._context.attempt), []
        except Exception as error:  # noqa: BLE001
            return None, [f"the cause evidence was not collected: {describe(error)}"]

    def _clean_up(self) -> list[str]:
        try:
            self._procedure.clean_up()
        except Exception as error:  # noqa: BLE001
            return [f"clean-up failed: {describe(error)}"]
        return []


def _attempt(number: int, result: CaseResult) -> dict[str, Any]:
    return {"attempt": number, "status": result.status.value, "recoverySeconds": result.recovery_seconds,
            "error": result.error, **result.notes}


def _outcome(observation: CaseObservation) -> str:
    if observation.error or observation.inconclusive:
        return observation.error or f"inconclusive: {observation.inconclusive}"
    return f"recovered in {observation.recovery_seconds:.0f} s"


class SuiteRunner:
    def __init__(self, harness: Harness, context: TargetContext, report: Callable[[str], None]) -> None:
        self._harness = harness
        self._context = context
        self._report = report

    def run(self, cases: Sequence[CaseSpec]) -> SuiteRun:
        run = SuiteRun()
        try:
            started = self._harness.clock.moment().utc
            self._harness.layer.create(self._harness.deadline)
            self._run_cases(cases, run)
            run.problems += self._entries_outside_cases(started) + self._refused_writes(started, run)
        except Exception as error:  # noqa: BLE001
            run.problems.append(describe(error))
        finally:
            run.problems += self._leave_healthy()
        return run

    def _run_cases(self, cases: Sequence[CaseSpec], run: SuiteRun) -> None:
        for index, spec in enumerate(cases):
            if self._harness.deadline.remaining() < PROCEDURES[spec.case_id].minimum_seconds:
                run.problems.append(f"no time was left to start {spec.case_id}")
                return
            self._run_case(spec, run, sum(PROCEDURES[later.case_id].minimum_seconds for later in cases[index + 1:]))

    def _run_case(self, spec: CaseSpec, run: SuiteRun, reserved_seconds: float) -> None:
        """Run the case, and again with a bigger job while its fault proved nothing and the later cases keep their time."""
        procedure, attempts = PROCEDURES[spec.case_id], []
        for number in range(1, procedure.max_attempts + 1):
            run.problems += self._wait_until_healthy()
            self._report(f"{spec.case_id}: starting" + (f" attempt {number}" if number > 1 else ""))
            observation = CaseRunner(self._harness, spec, self._context.for_attempt(number)).run()
            result = evaluate_case(spec, observation)
            attempts.append(_attempt(number, result))
            if procedure.max_attempts > 1:
                observation = replace(observation, notes={"attempts": list(attempts)})
            is_last = number == procedure.max_attempts
            has_time = self._harness.deadline.remaining() >= procedure.retry_seconds + reserved_seconds
            if result.status is OutcomeStatus.INCONCLUSIVE:
                observation = replace(observation, inconclusive=(
                    f"{observation.inconclusive}; {number} of {procedure.max_attempts} attempts"
                    + ("" if is_last or has_time else ", because the run has no time for another")))
            run.observations[spec.case_id] = observation
            self._report(f"{spec.case_id}: {_outcome(observation)}")
            if result.status is not OutcomeStatus.INCONCLUSIVE or not has_time:
                return

    def _entries_outside_cases(self, started: str) -> list[str]:
        """An entry no case answered for would otherwise be judged by nobody."""
        self._harness.inbox.read()
        kinds = self._harness.inbox.unjudged_kinds((started, self._harness.clock.moment().utc))
        return [f"ops-inbox entries appeared outside every case: {', '.join(sorted(kinds))}"] if kinds else []

    def _refused_writes(self, started: str, run: SuiteRun) -> list[str]:
        """A write that AWS keeps refusing the server fails no single case, so the whole run is searched for it."""
        log = ServerLog(self._harness.aws, self._harness.stack.installation.resources[LOG_GROUP_RESOURCE])
        window = (started, self._harness.clock.moment().utc)
        read = read_source(EvidenceSource.LOG, lambda: with_one_retry(
            lambda: log.read(window, [REFUSED_ACTIONS]), self._harness.deadline))
        if read.problem:
            run.refused_actions = {"notCollected": redact_value(read.problem)}
            if read.refused and self._harness.evidence.issues.is_open(LOG_ACCESS):
                return []
            return [f"the server's log could not be searched for refusals: {read.problem}"]
        run.refused_actions = refused_actions(read.facts)
        return repeated_write_refusals(run.refused_actions)

    def _wait_until_healthy(self) -> list[str]:
        """The next case may only start on a healthy install; if it stays broken, the run ends here.

        Alarms may take their time to clear, but an install that is itself broken for long is reported.
        """
        started, broken_until = self._harness.clock.monotonic(), 0.0
        problems: list[str] = []

        def healthy() -> bool:
            nonlocal broken_until
            self._read_inbox_if_answered()
            problems[:] = self._harness.stack.health_problems()
            if problems:
                broken_until = self._harness.clock.monotonic()
            problems.extend(self._harness.stack.alarm_problems())
            return not problems

        try:
            self._harness.deadline.wait_until(healthy, (HEALTHY_LIMIT_SECONDS, "the install to be healthy again"))
        except RuntimeError as error:
            raise RuntimeError(f"{error}: {'; '.join(problems)}") from error
        gap = max(broken_until - started, 0)
        self._report(f"before this case the install was unhealthy for {gap:.0f} s")
        return [f"the install was unhealthy for {gap:.0f} s outside every case"] if gap > GAP_LIMIT_SECONDS else []

    def _read_inbox_if_answered(self) -> None:
        try:
            self._harness.inbox.read()
        except ServiceError:
            # The run's last read must succeed, so an install that never answers still ends red.
            pass

    def _leave_healthy(self) -> list[str]:
        problems = []
        clock: Clock = self._harness.clock
        closing = Deadline.after(clock, CLEAN_UP_RESERVE_SECONDS)
        try:
            self._harness.layer.remove()
        except Exception as error:  # noqa: BLE001
            problems.append(f"the probe layer was left behind: {describe(error)}")
        left: list[str] = []

        def healthy() -> bool:
            left[:] = self._harness.stack.health_problems()
            return not left

        try:
            closing.wait_until(healthy, (CLEAN_UP_RESERVE_SECONDS, "a healthy install"))
        except Exception as error:  # noqa: BLE001
            problems.append(f"the install was left unhealthy: {describe(error)}: {'; '.join(left)}")
        return problems
