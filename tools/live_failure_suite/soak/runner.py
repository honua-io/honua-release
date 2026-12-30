"""Injects the planned faults under steady load and sweeps for lost work at the end."""

from __future__ import annotations

from dataclasses import replace
import re
from typing import Any, Callable, Sequence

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
from .candidate_runs import digest_of
from .faults import Fault
from .plan import PlannedInjection, SoakPlan
from .report import NO_TIME_LEFT, InjectionVerdict, SoakRun
from .rig_evidence import NO_LASTING_QUIET_KNOWN
from .steady_load import LONGEST_SILENCE_SECONDS, QUIET_SECONDS, LoadIdentity, SteadyLoad

ATTEMPT_TAG_KEY = "HonuaGateAttempt"
# Only the template built for qualification has this parameter; no customer's install and no lasting one does.
QUALIFICATION_PARAMETER = "QualificationFault"
# An alarm needs up to two periods of five minutes to clear.
SETTLE_LIMIT_SECONDS = 900.0
ALARM_RULE = "cloudwatch-alarm"
SERVER_IMAGE_PARAMETER = "ServerImageUri"


def require_disposable_install(aws: AwsCall, installation: Installation, context: TargetContext) -> None:
    """Beyond the suite's own guards: this very run must have created the stack, from the qualification template."""
    outer, install = (aws("cloudformation", "describe-stacks", "--stack-name", stack_id)["Stacks"][0]
                      for stack_id in (installation.stack_id, installation.install_id))
    validate_stack_tags(outer, {**context.required_stack_tags(), ATTEMPT_TAG_KEY: context.client_token})
    if QUALIFICATION_PARAMETER not in {item["ParameterKey"] for item in install.get("Parameters") or []}:
        raise InjectionGuardError("the install was not created from the qualification template")


def unexplained_alarms(explained_ids: Sequence[str], records: Sequence[dict[str, Any]]) -> list[str]:
    """The alarms the ops inbox reported in a case, less those its fault can rightly raise."""
    explained = re.compile(rf"(?<![\w-])(?:{'|'.join(explained_ids)})(?![\w-])")
    return sorted({str(record["title"]) for record in records
                   if record["rule"] == ALARM_RULE and not explained.search(str(record["title"]))})


class InjectionRunner(CaseRunner):
    def __init__(self, harness: Harness, fault: Fault, context: TargetContext) -> None:
        self._fault = fault
        super().__init__(harness, fault.spec, context)

    def procedure_type(self, spec: CaseSpec) -> type[Procedure]:
        return self._fault.procedure


class SoakRunner(SuiteRunner):
    def __init__(self, harness: Harness, context: TargetContext, report: Callable[[str], None]) -> None:
        super().__init__(harness, context, report)
        self._usual_alarms: frozenset[str] = frozenset()
        self._seen_while_settling: list[str] = []

    def soak(self, plan: SoakPlan, save: Callable[[SoakRun], None] = lambda _run: None) -> SoakRun:
        """Saves after every injection, so that a run that is cut off still leaves what it proved."""
        self._soak, self._save = SoakRun(plan), save
        self._load = SteadyLoad(self._harness, LoadIdentity(self._context.client_token, plan.request.seed))
        self._soak.started_at = self._harness.clock.moment().utc
        suite = self.run([item.fault.spec for item in plan.injections])
        self._soak.problems += suite.problems
        self._soak.refused_calls = list(self._harness.aws.refused_calls)
        self._soak.ended_at = self._harness.clock.moment().utc
        return self._soak

    def _run_cases(self, cases: Sequence[CaseSpec], run: SuiteRun) -> None:
        self._usual_alarms = self._harness.stack.active_alarms()
        self._soak.alarms_on_before = sorted(self._usual_alarms)
        self._soak.server_digest = digest_of(next(
            str(item.get("ParameterValue")) for item in self._harness.stack.parameters()
            if item["ParameterKey"] == SERVER_IMAGE_PARAMETER))
        self._load.start()
        try:
            for item in self._soak.plan.injections:
                if self._harness.deadline.remaining() < item.fault.seconds:
                    run.problems.append(f"{NO_TIME_LEFT} to start injection {item.number}")
                    break
                run.problems += self._wait_until_healthy()
                self._soak.verdicts.append(self._inject(item))
                self._save(self._soak)
        finally:
            self._load.stop()
            self._sweep()

    def _inject(self, item: PlannedInjection) -> InjectionVerdict:
        name = f"injection {item.number}, {item.fault.fault_id}"
        self._harness.clock.sleep(item.pause_seconds)
        started = self._harness.clock.monotonic()
        phases = PhaseLog(self._harness.clock, lambda phase: self._report(f"{name}: {phase}"))
        harness = replace(self._harness, phases=phases)
        # AWS answers a used token with the experiment it started before.
        context = replace(self._context, client_token=f"{self._context.client_token}-s{item.number}")
        observation = InjectionRunner(harness, item.fault, context).run()
        phases.end()
        result = evaluate_case(item.fault.spec, replace(observation, phases=tuple(phases.ended)))
        failed_requests = self._load.tally.failures_since(started)
        try:
            seconds, problems = self._settle()
        except Exception as error:  # noqa: BLE001
            # The case has its result, which must not be lost with the wait after it.
            seconds, problems = None, [NO_LASTING_QUIET_KNOWN + describe(error), *self._seen_while_settling]
        explained = item.fault.explained_alarms(self._context.stack_variant)
        problems += self._load_problems(started) + [
            f"an alarm this fault does not explain: {title}"
            for title in unexplained_alarms(explained, observation.ops_inbox_records)]
        verdict = InjectionVerdict(
            item, result, seconds, tuple(problems), observation.started_at, failed_requests)
        self._report(f"{name}: {verdict.outcome.value} {verdict.detail}")
        return verdict

    def _load_problems(self, started: float) -> list[str]:
        silence = self._load.tally.longest_silence(started, self._harness.clock.monotonic())
        return [f"the load stood still for {silence:.0f} s, so it cannot tell what a user met"] if (
            silence > LONGEST_SILENCE_SECONDS) else []

    def _settle(self) -> tuple[float, list[str]]:
        """Wait until every kind of load has been answered for a while without an error, and no alarm is left that was
        not there before the soak."""
        clock = self._harness.clock
        started = clock.monotonic()
        self._seen_while_settling = []

        def is_quiet() -> bool:
            self._read_inbox_if_answered()
            lasting = self._harness.stack.active_alarms() - self._usual_alarms
            self._seen_while_settling = self._load.shortfalls() + (
                [f"alarms stayed on: {', '.join(sorted(lasting))}"] if lasting else [])
            return clock.monotonic() - QUIET_SECONDS >= started and not self._seen_while_settling

        try:
            self._harness.deadline.wait_until(is_quiet, (SETTLE_LIMIT_SECONDS + POLL_SECONDS, "a quiet install"))
        except StepTimeout:
            problems = self._seen_while_settling
            return clock.monotonic() - started, [
                f"not back to normal, in the last {QUIET_SECONDS:.0f} s: {'; '.join(problems) or 'no lasting quiet'}"]
        return clock.monotonic() - started, []

    def _sweep(self) -> None:
        """Each invariant on its own, so that one that cannot be read hides no other."""
        soak = self._soak
        for step in (self._sweep_imports, self._sweep_writes, self._sweep_alarms):
            try:
                soak.sweep_problems += step()
            except Exception as error:  # noqa: BLE001
                soak.sweep_problems.append(describe(error))
        soak.load = self._load.to_dict()

    def _sweep_imports(self) -> list[str]:
        return self._load.finish_imports(self._harness.deadline)

    def _sweep_writes(self) -> list[str]:
        self._soak.ledger = self._load.ledger.verify(self._harness.layer.stored_features())
        return self._soak.ledger.problems

    def _sweep_alarms(self) -> list[str]:
        lasting = self._harness.stack.active_alarms() - self._usual_alarms
        return [f"alarms stayed on after the soak: {', '.join(sorted(lasting))}"] if lasting else []
