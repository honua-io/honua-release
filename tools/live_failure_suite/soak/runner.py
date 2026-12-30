"""Injects the planned faults under steady load and sweeps for lost work at the end."""

from __future__ import annotations

from dataclasses import replace
from typing import Callable, Sequence

from ..aws_calls import AwsCall
from ..case_session import Harness
from ..evaluator import evaluate_case
from ..gate_stack import Installation
from ..injectors import InjectionGuardError, TargetContext, validate_stack_tags
from ..models import CaseSpec
from ..phase_times import PhaseLog
from ..procedures import Procedure
from ..suite_runner import CaseRunner, SuiteRun, SuiteRunner, describe
from ..waiting import POLL_SECONDS, StepTimeout
from .faults import Fault
from .ledger import WriteLedger
from .plan import PlannedInjection, SoakPlan
from .report import InjectionVerdict, SoakRun
from .steady_load import SteadyLoad

ATTEMPT_TAG_KEY = "HonuaGateAttempt"
# Only the template built for qualification has this parameter; no customer's install and no lasting one does.
QUALIFICATION_PARAMETER = "QualificationFault"
QUIET_SECONDS = 120.0
# An alarm needs up to two periods of five minutes to clear.
SETTLE_LIMIT_SECONDS = 900.0


def require_disposable_install(aws: AwsCall, installation: Installation, context: TargetContext) -> None:
    """Beyond the suite's own guards: this very run must have created the stack, from the qualification template."""
    outer, install = (aws("cloudformation", "describe-stacks", "--stack-name", stack_id)["Stacks"][0]
                      for stack_id in (installation.stack_id, installation.install_id))
    validate_stack_tags(outer, {**context.required_stack_tags(), ATTEMPT_TAG_KEY: context.client_token})
    if QUALIFICATION_PARAMETER not in {item["ParameterKey"] for item in install.get("Parameters") or []}:
        raise InjectionGuardError("the install was not created from the qualification template")


class InjectionRunner(CaseRunner):
    def __init__(self, harness: Harness, fault: Fault, context: TargetContext) -> None:
        self._fault = fault
        super().__init__(harness, fault.spec, context)

    def procedure_type(self, spec: CaseSpec) -> type[Procedure]:
        return self._fault.procedure


class SoakRunner(SuiteRunner):
    def __init__(self, harness: Harness, context: TargetContext, report: Callable[[str], None]) -> None:
        super().__init__(harness, context, report)
        self._ledger = WriteLedger()
        self._load = SteadyLoad(harness, self._ledger, context.client_token)
        self._usual_alarms: frozenset[str] = frozenset()

    def soak(self, plan: SoakPlan) -> SoakRun:
        self._soak = SoakRun(plan)
        suite = self.run([item.fault.spec for item in plan.injections])
        self._soak.problems += suite.problems
        return self._soak

    def _run_cases(self, cases: Sequence[CaseSpec], run: SuiteRun) -> None:
        self._usual_alarms = self._harness.stack.active_alarms()
        self._load.start()
        try:
            for item in self._soak.plan.injections:
                if self._harness.deadline.remaining() < item.fault.seconds:
                    break
                run.problems += self._wait_until_healthy()
                self._soak.verdicts.append(self._inject(item))
        finally:
            self._load.stop()
            self._sweep()

    def _inject(self, item: PlannedInjection) -> InjectionVerdict:
        name = f"injection {item.number}, {item.fault.fault_id}"
        self._harness.clock.sleep(item.pause_seconds)
        phases = PhaseLog(self._harness.clock, lambda phase: self._report(f"{name}: {phase}"))
        harness = replace(self._harness, phases=phases)
        # AWS answers a used token with the experiment it started before.
        context = replace(self._context, client_token=f"{self._context.client_token}-s{item.number}")
        observation = InjectionRunner(harness, item.fault, context).run()
        phases.end()
        result = evaluate_case(item.fault.spec, replace(observation, phases=tuple(phases.ended)))
        seconds, problems = self._settle()
        verdict = InjectionVerdict(item, result, seconds, tuple(problems))
        self._report(f"{name}: {verdict.outcome.value} {verdict.detail}")
        return verdict

    def _settle(self) -> tuple[float, list[str]]:
        """Wait until the load has met no error for a while and no alarm is left that was not there before the soak."""
        clock = self._harness.clock
        started = clock.monotonic()
        lasting: frozenset[str] = frozenset()

        def is_quiet() -> bool:
            nonlocal lasting
            self._read_inbox_if_answered()
            lasting = self._harness.stack.active_alarms() - self._usual_alarms
            since = clock.monotonic() - QUIET_SECONDS
            return since >= started and not lasting and not self._load.tally.failures_since(since)

        try:
            self._harness.deadline.wait_until(is_quiet, (SETTLE_LIMIT_SECONDS + POLL_SECONDS, "a quiet install"))
        except StepTimeout:
            failures = self._load.tally.failures_since(clock.monotonic() - QUIET_SECONDS)
            return clock.monotonic() - started, [
                f"{len(lasting)} alarms stayed on ({', '.join(sorted(lasting))}) and {failures} requests failed in the "
                f"last {QUIET_SECONDS:.0f} s"]
        return clock.monotonic() - started, []

    def _sweep(self) -> None:
        """Each invariant on its own, so that one that cannot be read hides no other."""
        soak, tally = self._soak, self._load.tally
        for step in (self._sweep_imports, self._sweep_writes, self._sweep_alarms):
            try:
                soak.problems += step()
            except Exception as error:  # noqa: BLE001
                soak.problems.append(describe(error))
        soak.load = {"requests": tally.sent, "failedRequests": len(tally.failed_at), "errors": tally.error_samples,
                     "imports": len(self._load.imports)}

    def _sweep_imports(self) -> list[str]:
        return self._load.finish_imports(self._harness.deadline)

    def _sweep_writes(self) -> list[str]:
        self._soak.ledger = self._ledger.verify(self._harness.layer.stored_features())
        return self._soak.ledger.problems

    def _sweep_alarms(self) -> list[str]:
        lasting = self._harness.stack.active_alarms() - self._usual_alarms
        return [f"alarms stayed on after the soak: {', '.join(sorted(lasting))}"] if lasting else []
