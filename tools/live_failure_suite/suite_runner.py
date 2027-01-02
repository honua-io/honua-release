"""Runs the planned cases one after another against the test install and always cleans up."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Callable, Sequence

from .assertions import DataProbe, redact_value
from .case_evidence import CaseEvidence
from .case_session import CaseSession, Harness
from .cause_evidence import LOG_ACCESS, EvidenceSource
from .credential_rotation import CredentialRotation
from .evaluator import evaluate_case
from .evidence_reads import read_source, with_one_retry
from .injectors import TargetContext, verify_target_before_injection
from .mixed_load import MixedLoadRollingUpdate
from .hard_kill import WorkerKilledWithoutWarning
from .models import CaseObservation, CaseResult, CaseSpec, OutcomeStatus
from .ops_inbox import described, distinct_kinds, inbox_record, repeated_kinds
from .phase_times import (
    AWAITING_HEALTH,
    CHECKING_OUTCOME,
    CLEANING_UP,
    COLLECTING_CAUSE,
    CONFIRMING_FAULT,
    GATHERING_EVIDENCE,
    INJECTING,
    PREPARING,
    RECOVERING,
    WATCHING_INBOX,
    PhaseLog,
)
from .procedures import BakeWindowRelease, DatabaseFailover, GoodUpgrade, Procedure, RolledBackRelease, TaskKill
from .s3_fault import S3AccessDenied
from .server_log import LOG_GROUP_RESOURCE, REFUSED_ACTIONS, ServerLog, refused_actions, repeated_write_refusals
from .service_api import ServiceError
from .waiting import Clock, Deadline, StepTimeout
from .worker_job import WorkerKilledMidJob

HEALTHY_LIMIT_SECONDS = 1200.0
# Kept back from the run's time for its last clean-up.
CLEAN_UP_RESERVE_SECONDS = 600.0
# Replacing one task between cases is normal; a longer gap is an outage no case measures.
GAP_LIMIT_SECONDS = 300.0
# An alarm that clears needs one period of five minutes, and its notice some time to reach the inbox. With the shortest
# time of every case this just fits the time of a run.
INBOX_SETTLE_SECONDS = 480.0

PROCEDURES: dict[str, type[Procedure]] = {
    "ecs_task_kill": TaskKill,
    "database_failover": DatabaseFailover,
    "worker_killed_mid_job": WorkerKilledMidJob,
    "worker_killed_without_warning": WorkerKilledWithoutWarning,
    "bad_config_push": RolledBackRelease,
    "bad_image_deploy": RolledBackRelease,
    "expired_credential": CredentialRotation,
    "s3_access_denied": S3AccessDenied,
    "bake_time_synthetic_probe": BakeWindowRelease,
    "upgrade_good_image": GoodUpgrade,
    "upgrade_bad_image": RolledBackRelease,
    "upgrade_good_config": GoodUpgrade,
    "upgrade_bad_config": RolledBackRelease,
    "mixed_load_rolling_update": MixedLoadRollingUpdate,
}


@dataclass
class SuiteRun:
    observations: dict[str, CaseObservation] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    # How often AWS refused the server each action during the run, or why that is not known.
    refused_actions: dict[str, Any] = field(default_factory=dict)
    # The entries open before the first case, those that closed while the install settled, or why neither is known.
    inbox_at_rest: dict[str, Any] = field(default_factory=dict)
    inbox_outside_cases: list[dict[str, Any]] = field(default_factory=list)


def describe(error: BaseException) -> str:
    return str(redact_value(f"{type(error).__name__}: {error}"))


class CaseRunner:
    def __init__(self, harness: Harness, spec: CaseSpec, context: TargetContext) -> None:
        self._harness = harness
        self._context = context
        probe = DataProbe(f"{spec.case_id}-{context.client_token}", harness.layer.transport())
        self._session = CaseSession(harness, spec, probe)
        self._procedure = self.procedure_type(spec)(harness, self._session, context)
        self._changes_before_recovery: list[str] = []
        # Each measurement from the moment it is made, so that nothing that ends the case takes it away.
        self._measured: dict[str, Any] = {}
        self._unmade_checks: list[Exception] = []

    def procedure_type(self, spec: CaseSpec) -> type[Procedure]:
        return PROCEDURES[spec.case_id]

    def run(self) -> CaseObservation:
        """Observe the case; anything that goes wrong, clean-up included, becomes the observation's error."""
        problems = []
        try:
            self._inject()
            self._measure()
        # Any failure is a red case; the next lines still have to judge what it left and undo what it did.
        except Exception as error:  # noqa: BLE001
            problems.append(describe(error))
            problems += [text for text in self._judge_what_is_known() if text not in problems[0]]
        observation = replace(self._unmeasured(), **self._measured)
        self._harness.phases.enter(COLLECTING_CAUSE)
        notes = self._notes()
        evidence, uncollected = self._cause_evidence()
        self._harness.phases.enter(CLEANING_UP)
        problems += uncollected + self._clean_up()
        return replace(observation, error="; ".join(problems), notes=notes, cause_evidence=evidence,
                       rig_faults=self._harness.take_rig_faults())

    def expected_refusal_windows(self) -> tuple[tuple[tuple[str, str], frozenset[str]], ...]:
        return self._procedure.expected_refusal_windows()

    def _judge_what_is_known(self) -> list[str]:
        """What a case that broke off had seen by then. What it did not measure counts as not recovered."""
        session = self._session
        if session.fault is None:
            return []
        if "ops_inbox_records" not in self._measured:
            self._keep_inbox_entries()
        if session.recovery is None:
            waited = self._harness.clock.monotonic() - session.fault.monotonic
            return [f"no recovery was measured in the {waited:.0f} s since the fault"]
        steps = {"recovery_clock": self._keep_judged_recovery, "extra_checks": self._make_checks}
        problems = session.seen_after_recovery()
        for measurement, measure in steps.items():
            if measurement in self._measured:
                continue
            try:
                measure()
            except Exception as error:  # noqa: BLE001
                problems.append(describe(error))
        return problems + [describe(error) for error in self._unmade_checks]

    def _keep_judged_recovery(self) -> None:
        seconds, clock = self._procedure.judged_recovery(self._session.recovery)
        self._measured |= {"recovery_seconds": seconds, "recovery_clock": clock}

    def _keep_inbox_entries(self) -> None:
        entries = self._session.judged_inbox_entries()
        self._measured |= {
            "ops_inbox_entries": distinct_kinds(entries),
            "repeated_inbox_kinds": repeated_kinds(entries),
            "ops_inbox_records": tuple(self._harness.redacted([inbox_record(entry) for entry in entries]))}

    def _make_checks(self) -> None:
        """Keep the result of every check that can be made, and what the others met."""
        made = {}
        for group in self._procedure.check_groups():
            try:
                made |= group()
            except Exception as error:  # noqa: BLE001
                self._unmade_checks.append(error)
        self._measured["extra_checks"] = made

    def _inject(self) -> None:
        self._harness.phases.enter(PREPARING)
        verify_target_before_injection(self._harness.aws, self._session.spec, self._context)
        self._procedure.prepare()
        self._require_healthy()
        self._session.write_baseline()
        self._harness.phases.enter(INJECTING)
        self._procedure.inject()
        self._session.injected = self._harness.clock.moment()
        self._harness.phases.enter(CONFIRMING_FAULT)
        self._procedure.confirm_fault()

    def _require_healthy(self) -> None:
        """What was already found unhealthy is reported also when the next read fails."""
        found: list[str] = []
        try:
            for problem in self._harness.stack.each_health_problem():
                found.append(problem)
            found += self._harness.stack.alarm_problems()
        except Exception as error:  # noqa: BLE001
            if not found:
                raise
            found.append(describe(error))
        if found:
            raise RuntimeError(f"nothing was injected, because the install is not healthy: {'; '.join(found)}")

    def _measure(self) -> None:
        phases, measured = self._harness.phases, self._measured
        phases.enter(RECOVERING)
        recovery = self._session.wait_for_recovery(self._procedure.restored, self._procedure.monitoring_seconds)
        self._changes_before_recovery = self._session.operator_actions(recovery)
        measured |= {"recovery_seconds": recovery.seconds, "operator_actions": len(self._changes_before_recovery)}
        phases.enter(GATHERING_EVIDENCE)
        self._procedure.gather_evidence()
        phases.enter(WATCHING_INBOX)
        self._session.settle_inbox(self._procedure.quiet_inbox_seconds)
        phases.enter(CHECKING_OUTCOME)
        self._session.require_lasting_recovery()
        measured["data_probe"] = self._session.verify_probe()
        self._keep_judged_recovery()
        self._keep_inbox_entries()
        self._make_checks()
        if self._unmade_checks:
            raise self._unmade_checks[0]
        measured["inconclusive"] = self._procedure.inconclusive()

    def _unmeasured(self) -> CaseObservation:
        fault = self._session.fault
        return CaseObservation(
            case_id=self._session.spec.case_id,
            executed=self._session.injected is not None,
            stack_name=self._context.stack_name,
            fault_agent=self._context.fault_agent,
            started_at=fault.utc if fault else "",
            ended_at=self._harness.clock.moment().utc,
        )

    def _notes(self) -> dict[str, Any]:
        changes = self._changes_before_recovery
        own = {"changesBeforeRecovery": changes} if changes else {}
        try:
            return {**self._procedure.notes(), **own}
        except Exception as error:  # noqa: BLE001
            return {"notCollected": describe(error), **own}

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


def _outcome(result: CaseResult) -> str:
    recovered = result.recovery_seconds
    return f"{result.status.value}: {result.error or f'recovered in {recovered:.0f} s'}"


class SuiteRunner:
    def __init__(self, harness: Harness, context: TargetContext, report: Callable[[str], None]) -> None:
        self._harness = harness
        self._context = context
        # An error may quote a text of several lines, and a job takes a line that starts with "::" for a command.
        self._report = lambda line: report(" ".join(line.split()))
        self._exempt_refusals: list[tuple[tuple[str, str], frozenset[str]]] = []

    def run(self, cases: Sequence[CaseSpec]) -> SuiteRun:
        run = SuiteRun()
        try:
            for step in (partial(self._run_all, cases), self._judge_entries_outside_cases):
                try:
                    step(run)
                except Exception as error:  # noqa: BLE001
                    run.problems.append(describe(error))
        finally:
            run.problems += [*self._leave_healthy(), *self._harness.take_rig_faults()]
        return run

    def _run_all(self, cases: Sequence[CaseSpec], run: SuiteRun) -> None:
        self._judge_inbox_at_rest(run)
        started = self._harness.clock.moment().utc
        self._harness.layer.create(self._harness.deadline)
        self._run_cases(cases, run)
        self._harness.inbox.read_in_full(self._harness.deadline)
        run.problems += self._refused_writes(started, run)

    def _judge_inbox_at_rest(self, run: SuiteRun) -> None:
        """An entry that stays open on a healthy install fails the run, whenever the server dates it. Judged before the
        probe layer exists, because an import or a publication can open entries of its own."""
        run.problems += self._wait_until_healthy()
        self._report("ops inbox: settling")
        started = self._harness.clock.monotonic()
        unread = self._settle_inbox()
        still_open, closed = self._harness.inbox.report_at_rest()
        run.inbox_at_rest = {"open": self._records(still_open), "closedWhileSettling": self._records(closed)}
        run.problems += self._inbox_problem("open at rest, before any case", still_open)
        if unread:
            run.inbox_at_rest["notRead"] = unread
            run.problems.append(f"the ops inbox could not be read at rest: {unread}")
        self._report(f"ops inbox: {'not read' if unread else 'settled'} after "
                     f"{self._harness.clock.monotonic() - started:.0f} s, {len(still_open)} open, {len(closed)} closed")

    def _settle_inbox(self) -> str:
        """Wait until the inbox stays empty or its time is over, and say why when it could not be read by then."""
        inbox, problem = self._harness.inbox, ""

        def stays_empty() -> bool:
            nonlocal problem
            problem = ""
            try:
                inbox.read()
            except ServiceError as error:
                if not error.is_transient:
                    raise
                problem = describe(error)
            return inbox.stays_empty

        try:
            self._harness.deadline.wait_until(stays_empty, (INBOX_SETTLE_SECONDS, "the ops inbox to stay empty"))
        except StepTimeout as error:
            return problem or ("" if inbox.has_open_entries else describe(error))
        except Exception as error:  # noqa: BLE001
            return describe(error)
        return ""

    def _records(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self._harness.redacted([inbox_record(entry) for entry in entries])

    def _inbox_problem(self, where: str, entries: list[dict[str, Any]]) -> list[str]:
        return [f"ops-inbox entries {where}: {', '.join(sorted(distinct_kinds(entries)))}; "
                f"{'; '.join(map(described, self._records(entries)))}"] if entries else []

    def _run_cases(self, cases: Sequence[CaseSpec], run: SuiteRun) -> None:
        for index, spec in enumerate(cases):
            if self._harness.deadline.remaining() < PROCEDURES[spec.case_id].minimum_seconds:
                run.problems.append(f"no time was left to start {spec.case_id}")
                return
            self._run_case(spec, run, sum(PROCEDURES[later.case_id].minimum_seconds for later in cases[index + 1:]))

    def _run_case(self, spec: CaseSpec, run: SuiteRun, reserved_seconds: float) -> None:
        """Run the case and keep the times of its phases, also when it could not start or ended the run."""
        phases = PhaseLog(self._harness.clock, lambda phase: self._report(f"{spec.case_id}: {phase}"))
        try:
            self._run_attempts((spec, replace(self._harness, phases=phases)), run, reserved_seconds)
        finally:
            phases.end()
            seen = run.observations.get(spec.case_id) or CaseObservation(
                spec.case_id, executed=False, skipped_reason="the case never started")
            run.observations[spec.case_id] = replace(
                seen, phases=tuple(phases.ended), rig_faults=(*seen.rig_faults, *self._harness.take_rig_faults()))

    def _run_attempts(self, case: tuple[CaseSpec, Harness], run: SuiteRun, reserved_seconds: float) -> None:
        """Again with a bigger job while the fault proved nothing and the later cases keep their time."""
        spec, harness = case
        procedure, attempts = PROCEDURES[spec.case_id], []
        for number in range(1, procedure.max_attempts + 1):
            harness.phases.attempt = number
            harness.phases.enter(AWAITING_HEALTH)
            run.problems += self._wait_until_healthy()
            self._report(f"{spec.case_id}: starting" + (f" attempt {number}" if number > 1 else ""))
            runner = CaseRunner(harness, spec, self._context.for_attempt(number))
            observation = runner.run()
            self._exempt_refusals.extend(runner.expected_refusal_windows())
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
            self._report(f"{spec.case_id}: {_outcome(evaluate_case(spec, observation))}")
            if result.status is not OutcomeStatus.INCONCLUSIVE or not has_time:
                return

    def _judge_entries_outside_cases(self, run: SuiteRun) -> None:
        """An entry no case answered for would otherwise be judged by nobody, also when the run ended early."""
        entries = self._harness.inbox.unjudged_entries()
        run.inbox_outside_cases = self._records(entries)
        run.problems += self._inbox_problem("appeared outside every case", entries)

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
        run.refused_actions = refused_actions(read.facts, exempt=self._exempt_refusals)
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
        self._report(f"until now the install was unhealthy for {gap:.0f} s")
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
