"""Runs the planned cases one after another against the test install and always cleans up."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Callable, Sequence

from .assertions import DataProbe, redact_value
from .case_session import CaseSession, Harness
from .credential_rotation import CredentialRotation
from .gate_stack import as_utc
from .injectors import TargetContext, verify_target_before_injection
from .models import CaseObservation, CaseSpec
from .procedures import BakeWindowRelease, DatabaseFailover, GoodUpgrade, Procedure, RolledBackRelease, TaskKill
from .waiting import Clock, Deadline
from .worker_job import WorkerKilledMidJob

HEALTHY_LIMIT_SECONDS = 1200.0
# Kept back from the run's time for its last clean-up.
CLEAN_UP_RESERVE_SECONDS = 600.0
CASE_MINIMUM_SECONDS = 900.0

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
        problems += self._clean_up()
        return replace(observation, error="; ".join(problems))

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
        recovery = self._session.wait_for_recovery(self._procedure.restored)
        actions = self._session.operator_actions(recovery)
        self._session.settle_inbox()
        self._session.require_lasting_recovery()
        probe = self._session.verify_probe()
        return replace(
            self._unmeasured(),
            recovery_seconds=recovery.seconds,
            data_probe=probe,
            operator_actions=len(actions),
            ops_inbox_entries=self._session.inbox_rules(),
            extra_checks=self._procedure.checks(),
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

    def _clean_up(self) -> list[str]:
        try:
            self._procedure.clean_up()
        except Exception as error:  # noqa: BLE001
            return [f"clean-up failed: {describe(error)}"]
        return []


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
            run.problems += self._entries_outside_cases(started, run)
        except Exception as error:  # noqa: BLE001
            run.problems.append(describe(error))
        finally:
            run.problems += self._leave_healthy()
        return run

    def _run_cases(self, cases: Sequence[CaseSpec], run: SuiteRun) -> None:
        for spec in cases:
            if self._harness.deadline.remaining() < CASE_MINIMUM_SECONDS:
                run.problems.append(f"no time was left to start {spec.case_id}")
                return
            self._wait_until_healthy()
            self._report(f"{spec.case_id}: starting")
            observation = CaseRunner(self._harness, spec, self._context).run()
            run.observations[spec.case_id] = observation
            self._report(f"{spec.case_id}: {observation.error or f'recovered in {observation.recovery_seconds:.0f} s'}")

    def _entries_outside_cases(self, started: str, run: SuiteRun) -> list[str]:
        """An entry detected after its case had ended would otherwise be judged by nobody."""
        windows = [(as_utc(item.started_at), as_utc(item.ended_at)) for item in run.observations.values()
                   if item.started_at]
        late = [finding["rule"] for finding in self._harness.api.findings()
                if as_utc(finding["detectedAt"]) >= as_utc(started)
                and not any(begin <= as_utc(finding["detectedAt"]) <= end for begin, end in windows)]
        return [f"ops-inbox entries appeared outside every case: {', '.join(sorted(set(late)))}"] if late else []

    def _wait_until_healthy(self) -> None:
        """The next case may only start on a healthy install; if it stays broken, the run ends here."""
        problems: list[str] = []

        def healthy() -> bool:
            problems[:] = self._harness.stack.health_problems() + self._harness.stack.alarm_problems()
            return not problems

        try:
            self._harness.deadline.wait_until(healthy, (HEALTHY_LIMIT_SECONDS, "the install to be healthy again"))
        except RuntimeError as error:
            raise RuntimeError(f"{error}: {'; '.join(problems)}") from error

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
