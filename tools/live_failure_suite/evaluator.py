"""Fail-closed assertion evaluator and suite aggregator."""

from __future__ import annotations

import datetime as dt
import math
from typing import Any, Sequence

from .assertions import inbox_kind, observed_at, parse_utc
from .cause_evidence import EvidenceStatus
from .fault_agent import record_problems
from .models import (
    CAUSE_EVIDENCE_ASSERTION,
    AssertionResult,
    CaseObservation,
    CaseResult,
    CaseSpec,
    Expectation,
    OutcomeStatus,
    StackVariant,
    SuiteSummary,
    seconds_since_fault,
)
from .ops_inbox import described
from .phase_times import phase_table

# Room for a refusal that names every tag it searched for.
SUMMARY_DETAIL_LIMIT = 600
EVIDENCE_HELD_LIMIT = 300
ACCOUNTED_EVIDENCE = (EvidenceStatus.FOUND, EvidenceStatus.NOT_APPLICABLE)
WAITING_EVIDENCE = (EvidenceStatus.EXPECTED_MISSING, EvidenceStatus.UNAVAILABLE)

COUNT_KEYS = (
    OutcomeStatus.PASS.value,
    OutcomeStatus.EXPECTED_FAIL.value,
    OutcomeStatus.UNEXPECTED_FAIL.value,
    OutcomeStatus.UNEXPECTED_PASS.value,
    OutcomeStatus.SKIPPED.value,
    OutcomeStatus.MISSING_ASSERTION.value,
    OutcomeStatus.INCONCLUSIVE.value,
    OutcomeStatus.RIG_FAULT.value,
)


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_recovery_time(spec: CaseSpec, obs: CaseObservation) -> AssertionResult:
    value = obs.recovery_seconds
    if value is None:
        return AssertionResult("recovery_time", False, False, "recovery_seconds missing")
    if not _is_finite_number(value):
        return AssertionResult("recovery_time", True, False, "recovery_seconds is not finite", value)
    if value <= 0:
        return AssertionResult("recovery_time", True, False, "recovery_seconds must be positive", value)
    limit = spec.pass_rule.max_recovery_seconds
    ok = float(value) <= limit
    detail = f"{value:.1f}s <= {limit:.1f}s" if ok else f"RTO exceeded: {value:.1f}s > {limit:.1f}s"
    return AssertionResult("recovery_time", True, ok, detail, float(value))


def _probe_window_problem(obs: CaseObservation) -> str:
    """Why the probe's writes do not span the fault, or an empty string when they do."""
    probe = obs.data_probe
    moments = [parse_utc(value) for value in (
        probe.written_at, obs.started_at, probe.last_acknowledged_at, probe.verified_at, obs.ended_at)]
    if None in moments:
        return "data probe or fault timestamps missing"
    first_write, fault, last_write, verified, ended = moments
    if not first_write < fault < last_write < verified <= ended:
        return "data probe needs writes before and after the fault started, all verified before the case ended"
    recovery = obs.seconds_to_recover
    if not _is_finite_number(recovery) or verified < fault + dt.timedelta(seconds=recovery):
        return "data probe was verified before recovery"
    return ""


def _check_data_probe(spec: CaseSpec, obs: CaseObservation) -> AssertionResult:
    if not spec.pass_rule.require_data_probe:
        return AssertionResult("data_integrity_probe", True, True, "not required")
    probe = obs.data_probe
    if probe is None:
        return AssertionResult("data_integrity_probe", False, False, "data integrity probe missing")
    if not probe.expected_checksum or not probe.observed_checksum:
        return AssertionResult("data_integrity_probe", False, False, "data probe checksum missing")
    if not probe.matched:
        return AssertionResult(
            "data_integrity_probe", True, False, "data loss probe checksum mismatch", probe.probe_id)
    problem = _probe_window_problem(obs)
    return AssertionResult(
        "data_integrity_probe", True, not problem, problem or "every acknowledged write read back", probe.probe_id)


def _check_operator_action(spec: CaseSpec, obs: CaseObservation) -> AssertionResult:
    if not spec.pass_rule.require_zero_operator_action:
        return AssertionResult("no_operator_action", True, True, "not required")
    actions = obs.operator_actions
    if actions is None:
        return AssertionResult("no_operator_action", False, False, "operator_actions missing")
    if isinstance(actions, bool) or not isinstance(actions, int) or actions < 0:
        return AssertionResult("no_operator_action", True, False, "invalid operator_actions count", actions)
    ok = actions == 0
    detail = "the run changed nothing between injection and recovery" if ok else f"operator action detected: {actions}"
    return AssertionResult("no_operator_action", True, ok, detail, actions)


def _check_ops_inbox(spec: CaseSpec, obs: CaseObservation) -> AssertionResult:
    expected = spec.pass_rule.expected_ops_inbox_kind
    entries = obs.ops_inbox_entries
    if entries is None:
        return AssertionResult("ops_inbox_entry", False, False, "ops_inbox_entries missing")
    unexpected = sorted(set(entries) - {expected, *spec.pass_rule.tolerated_ops_inbox_kinds})
    if expected is None or unexpected:
        records = [described(record) for record in obs.ops_inbox_records if inbox_kind(record) in unexpected]
        detail = ("; ".join([f"unexpected ops-inbox entries: {', '.join(unexpected)}", *records])
                  if unexpected else "ops inbox stayed quiet")
        return AssertionResult("ops_inbox_entry", True, not unexpected, detail, list(entries))
    if obs.repeated_inbox_kinds:
        detail = "; ".join(f"{count} ops-inbox entries '{kind}' for one fault" for kind, count in obs.repeated_inbox_kinds.items())
        return AssertionResult("ops_inbox_entry", True, False, detail, list(entries))
    ok = expected in entries
    detail = (
        f"found expected ops-inbox entry '{expected}'"
        if ok
        else f"missing expected ops-inbox entry '{expected}'"
    )
    return AssertionResult("ops_inbox_entry", True, ok, detail, list(entries))


def _check_extra(name: str, obs: CaseObservation) -> AssertionResult:
    payload = obs.extra_checks.get(name)
    if not isinstance(payload, dict):
        return AssertionResult(name, False, False, f"assertion '{name}' missing")
    executed = payload.get("executed") is True
    passed = executed and payload.get("passed") is True
    detail = str(payload.get("detail") or ("" if passed else f"assertion '{name}' failed"))
    return AssertionResult(name, executed, passed, detail, payload.get("measured"))


def _is_shown(judged: dict[str, Any]) -> bool:
    """Whether the evidence is there, or an open issue accounts for its absence."""
    if judged.get("status") in WAITING_EVIDENCE:
        return bool(judged.get("openIssues"))
    return judged.get("status") in ACCOUNTED_EVIDENCE


def _check_cause_evidence(spec: CaseSpec, obs: CaseObservation) -> AssertionResult:
    judged = {item.get("shows"): item for item in obs.cause_evidence or []}
    lacking = [item.shows for item in spec.pass_rule.cause_evidence if item.shows not in judged]
    if lacking:
        return AssertionResult(
            CAUSE_EVIDENCE_ASSERTION, False, False, f"cause evidence not judged: {', '.join(lacking)}")
    problems = [f"not shown: {item['shows']} ({item.get('source')}): {item.get('held', '')}"
                for item in judged.values() if not _is_shown(item)]
    return AssertionResult(CAUSE_EVIDENCE_ASSERTION, True, not problems,
                           "; ".join(problems) or "the evidence names the cause", list(judged.values()))


def _check_fault_agent(obs: CaseObservation) -> AssertionResult:
    problems = record_problems(obs.fault_agent)
    return AssertionResult("fault_agent_recorded", True, not problems,
                           "; ".join(problems) or "the record says how the task differs from a customer's", obs.fault_agent)


def _collect_assertions(spec: CaseSpec, obs: CaseObservation) -> tuple[AssertionResult, ...]:
    core = {
        "recovery_time": _check_recovery_time(spec, obs),
        "data_integrity_probe": _check_data_probe(spec, obs),
        "no_operator_action": _check_operator_action(spec, obs),
        "ops_inbox_entry": _check_ops_inbox(spec, obs),
        CAUSE_EVIDENCE_ASSERTION: _check_cause_evidence(spec, obs),
    }
    ordered = []
    for name in spec.pass_rule.required_assertions():
        ordered.append(core[name] if name in core else _check_extra(name, obs))
    if spec.required_stack_variant is StackVariant.HARD_KILL:
        ordered.append(_check_fault_agent(obs))
    return tuple(ordered)


def _missing_names(assertions: tuple[AssertionResult, ...]) -> tuple[str, ...]:
    return tuple(item.name for item in assertions if not item.executed)


def _classify_status(
    spec: CaseSpec,
    assertions: tuple[AssertionResult, ...],
    obs: CaseObservation,
) -> OutcomeStatus:
    if obs.rig_faults:
        return OutcomeStatus.RIG_FAULT
    if not obs.executed:
        return OutcomeStatus.SKIPPED
    if obs.error:
        return OutcomeStatus.UNEXPECTED_FAIL
    if _missing_names(assertions):
        return OutcomeStatus.MISSING_ASSERTION
    if not _is_finite_number(obs.recovery_seconds) or obs.recovery_seconds <= 0:
        return OutcomeStatus.UNEXPECTED_FAIL
    failed = {item.name for item in assertions if not item.passed}
    if obs.inconclusive:
        return OutcomeStatus.UNEXPECTED_FAIL if failed else OutcomeStatus.INCONCLUSIVE
    if spec.expectation is Expectation.PASS:
        return OutcomeStatus.PASS if not failed else OutcomeStatus.UNEXPECTED_FAIL
    if not failed:
        return OutcomeStatus.UNEXPECTED_PASS
    allowed = set(spec.pass_rule.expected_failure_assertions)
    required = set(spec.pass_rule.required_failure_assertions)
    if allowed and failed <= allowed and (not required or bool(failed & required)):
        return OutcomeStatus.EXPECTED_FAIL
    return OutcomeStatus.UNEXPECTED_FAIL


def evaluate_case(spec: CaseSpec, obs: CaseObservation) -> CaseResult:
    if obs.case_id != spec.case_id:
        raise ValueError(f"Observation case_id '{obs.case_id}' does not match '{spec.case_id}'")
    always = {
        "case_id": spec.case_id, "kind": spec.kind, "expectation": spec.expectation,
        "recovery_limit": spec.pass_rule.recovery_limit, "expectation_note": spec.expectation_note,
        "notes": obs.notes, "rig_faults": obs.rig_faults, "phases": obs.phases,
        "observed_at": observed_at(obs.ended_at),
    }
    if not obs.executed:
        reason = obs.skipped_reason or obs.error or "case was skipped or did not execute"
        return CaseResult(
            **always,
            status=_classify_status(spec, (), obs),
            assertions=(),
            missing_assertions=spec.pass_rule.required_assertions(),
            error="; ".join([*obs.rig_faults, reason]),
            executed=False,
        )
    assertions = _collect_assertions(spec, obs)
    missing = _missing_names(assertions)
    status = _classify_status(spec, assertions, obs)
    error = _case_error(status, obs, assertions)
    return CaseResult(
        **always,
        status=status,
        assertions=assertions,
        missing_assertions=missing,
        error=error,
        recovery_seconds=obs.recovery_seconds,
        recovery_clock=obs.recovery_clock,
        ops_inbox_records=obs.ops_inbox_records,
    )


def _case_error(status: OutcomeStatus, obs: CaseObservation, assertions: tuple[AssertionResult, ...]) -> str:
    failed = [item.detail or item.name for item in assertions if item.executed and not item.passed]
    if status is OutcomeStatus.RIG_FAULT or obs.error:
        return "; ".join([*obs.rig_faults, *([obs.error] if obs.error else []), *failed])
    if status is OutcomeStatus.UNEXPECTED_PASS:
        return "expected_fail case passed all assertions; update expectation to pass"
    if status is OutcomeStatus.MISSING_ASSERTION:
        names = ", ".join(item.name for item in assertions if not item.executed)
        return f"missing assertions: {names}"
    if status is OutcomeStatus.INCONCLUSIVE:
        return f"inconclusive: {obs.inconclusive}"
    return "; ".join(failed)


def _fail_reasons(
    planned: Sequence[CaseSpec],
    results: tuple[CaseResult, ...],
    counts: dict[str, int],
) -> tuple[str, ...]:
    reasons: list[str] = []
    if not planned:
        reasons.append("zero cases planned")
    executed = sum(1 for item in results if item.executed)
    if executed == 0:
        reasons.append("zero cases executed")
    if executed != len(planned):
        reasons.append(f"executed {executed} of {len(planned)} planned cases")
    for key, label in (
        (OutcomeStatus.SKIPPED.value, "skipped cases"),
        (OutcomeStatus.MISSING_ASSERTION.value, "cases with missing assertions"),
        (OutcomeStatus.UNEXPECTED_FAIL.value, "unexpected failures"),
        (OutcomeStatus.UNEXPECTED_PASS.value, "unexpected passes"),
        (OutcomeStatus.INCONCLUSIVE.value, "inconclusive cases"),
        (OutcomeStatus.RIG_FAULT.value, "rig faults"),
    ):
        if counts[key] > 0:
            reasons.append(f"{counts[key]} {label}")
    for item in results:
        reasons += [f"{item.case_id}: {fault}" for fault in item.rig_faults]
        failed = [assertion.name for assertion in item.assertions if assertion.executed and not assertion.passed]
        if item.rig_faults and failed:
            reasons.append(f"{item.case_id}: beside its rig fault it failed {', '.join(failed)}")
    return tuple(reasons)


def evaluate_suite(
    planned: Sequence[CaseSpec],
    observations: dict[str, CaseObservation],
    run_problems: Sequence[str] = (),
) -> SuiteSummary:
    """Judge every planned case; a problem of the run itself, such as a failed clean-up, also fails the suite."""
    results: list[CaseResult] = []
    for spec in planned:
        obs = observations.get(spec.case_id)
        if obs is None:
            obs = CaseObservation(case_id=spec.case_id, executed=False, skipped_reason="observation missing")
        results.append(evaluate_case(spec, obs))
    counts = dict.fromkeys(COUNT_KEYS, 0)
    for result in results:
        counts[result.status.value] += 1
    result_tuple = tuple(results)
    executed = sum(1 for item in result_tuple if item.executed)
    reasons = _fail_reasons(planned, result_tuple, counts)
    unplanned = sorted(set(observations) - {spec.case_id for spec in planned})
    if unplanned:
        reasons += (f"observations for unplanned cases: {', '.join(unplanned)}",)
    reasons += tuple(run_problems)
    overall = "pass" if not reasons else "fail"
    return SuiteSummary(
        overall=overall,
        exit_code=0 if overall == "pass" else 1,
        planned_count=len(planned),
        executed_count=executed,
        counts=counts,
        reasons=reasons,
        results=result_tuple,
    )


def _seconds(value: object) -> str:
    return f"{value:.1f}" if _is_finite_number(value) else ""


def _limit(limit: dict[str, Any]) -> str:
    return _seconds(limit["seconds"]) + (" (provisional)" if limit["provisional"] else "")


def _attempt_line(case_id: str, attempt: dict[str, Any]) -> str:
    """One attempt of a case that may repeat its fault with a bigger import."""
    progress = ", ".join(
        f"{item['rowsProcessed']} rows after {item['secondsSinceQueued']} s"
        for item in attempt.get("progressAtFault") or []) or "not reached"
    return (f"\n`{case_id}` attempt {attempt['attempt']}: {attempt.get('rowsPerImport')} rows per import, "
            f"at the fault {progress}, `{attempt['status']}`")


def _cell(text: str, limit: int) -> str:
    return " ".join(text.replace("|", "/").split())[:limit]


def _cut_details(summary: SuiteSummary) -> list[str]:
    """In full what a cell of the table cut off, because the end may name what a clean-up left behind."""
    return [f"\n`{item.case_id}` in full: {' '.join(item.error.split())}"
            for item in summary.results if len(item.error) > SUMMARY_DETAIL_LIMIT]


def _cause_evidence_table(summary: SuiteSummary) -> list[str]:
    rows = [f"| `{result.case_id}` | {item['shows']} | {item['source']} | `{item['status']}` | "
            f"{', '.join(item['providedBy'])} | {_cell(item['held'], EVIDENCE_HELD_LIMIT)} |"
            for result in summary.results for assertion in result.assertions
            if assertion.name == CAUSE_EVIDENCE_ASSERTION for item in assertion.measured or []]
    return ["", "| Case | Must show | Source | Evidence | Provided by | The source held |",
            "| --- | --- | --- | --- | --- | --- |", *rows] if rows else []


def render_summary_markdown(summary: SuiteSummary) -> str:
    lines = [
        f"## Live failure suite: **{summary.overall.upper()}**",
        "",
        (
            f"Planned: {summary.planned_count} | Executed: {summary.executed_count} | "
            f"Passed: {summary.counts['pass']} | Expected fail: {summary.counts['expected_fail']} | "
            f"Unexpected fail: {summary.counts['unexpected_fail']} | "
            f"Unexpected pass: {summary.counts['unexpected_pass']} | "
            f"Skipped: {summary.counts['skipped']} | "
            f"Missing assertions: {summary.counts['missing_assertion']} | "
            f"Inconclusive: {summary.counts['inconclusive']} | "
            f"Rig faults: {summary.counts['rig_fault']}"
        ),
        "",
    ]
    if summary.reasons:
        lines.append("Failure reasons: " + "; ".join(summary.reasons))
        lines.append("")
    lines.extend([
        "| Case | Kind | Expectation | Status | Judged recovery (s) | Limit (s) | Since the task was stopped (s) "
        "| Since the experiment or update was requested (s) | Judged from | Detail |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for item in summary.results:
        clock = item.recovery_clock
        detail = _cell(item.error, SUMMARY_DETAIL_LIMIT)
        lines.append(
            f"| `{item.case_id}` | {item.kind.value} | {item.expectation.value} | "
            f"`{item.status.value}` | {_seconds(item.recovery_seconds)} | {_limit(item.recovery_limit)} | "
            f"{_seconds(clock.get('secondsSinceTaskStopped'))} | "
            f"{_seconds(seconds_since_fault(clock))} | {clock.get('judgedFrom', '')} | {detail} |"
        )
    lines += _cut_details(summary)
    lines += [_attempt_line(item.case_id, attempt)
              for item in summary.results for attempt in item.notes.get("attempts") or []]
    lines += _cause_evidence_table(summary)
    lines += phase_table((item.case_id, item.phases) for item in summary.results)
    return "\n".join(lines) + "\n"
