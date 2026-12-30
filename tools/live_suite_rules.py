"""The gate plan repeats the limits of the live failure suite, so that nobody can loosen a case on one side only."""
from __future__ import annotations

from live_failure_suite import CASES, StackVariant

AVAILABILITY = {None: None, StackVariant.STANDARD: 'Standard', StackVariant.HARD_KILL: 'Standard', StackVariant.HIGH_AVAILABILITY: 'High'}
NEEDS_FAULT_RULE = frozenset({'worker_killed_mid_job', 'storage_outage', 'storage_throttled', 'database_connections_exhausted', 'zone_loss',
                              'origin_unreachable', 'restore_boots_product', 'failed_rollback_repaired'})
WRITES_STOP = frozenset({'database_connections_exhausted', 'origin_unreachable', 'restore_boots_product'})


def suite_rule(case: str) -> dict:
    """The parts of a case of the live suite that decide whether it passes, as the gate plan writes them."""
    spec = CASES[case]
    passes = spec.pass_rule
    return {'maxRecoverySeconds': passes.max_recovery_seconds, 'provisional': passes.limit_is_provisional,
            'availability': AVAILABILITY[spec.required_stack_variant], 'notice': passes.expected_ops_inbox_kind,
            'tolerated': list(passes.tolerated_ops_inbox_kinds), 'expectation': spec.expectation.value,
            'dataProbe': passes.require_data_probe, 'noOperatorAction': passes.require_zero_operator_action,
            'assertions': list(passes.extra_assertions),
            'expectedFailures': list(passes.expected_failure_assertions), 'requiredFailures': list(passes.required_failure_assertions)}


def _contradictions(case: dict) -> list[str]:
    """Where the fault rule and the suite's rule of one case disagree."""
    rule, suite = case['fault'], case['suite']
    problems = []
    if rule['recovery'].get('maxSeconds') != suite['maxRecoverySeconds']:
        problems.append(f'the fault rule allows {rule["recovery"].get("maxSeconds")} s, the suite {suite["maxRecoverySeconds"]} s')
    if suite['availability'] not in (None, rule['install'].get('Availability')):
        problems.append(f'the suite runs it with Availability {suite["availability"]}')
    if ('event' in rule) != (suite['notice'] is None):
        problems.append('the fault rule and the suite disagree on whether the operator is told')
    return problems


def case_problems(case: dict) -> list[str]:
    name = case['id']
    if name in NEEDS_FAULT_RULE and 'fault' not in case:
        return ['this case needs a fault rule']
    if 'fault' in case and ('writesStop' in case['fault']) != (name in WRITES_STOP):
        return [f'writesStop holds for {sorted(WRITES_STOP)} and for no other case']
    if name in NEEDS_FAULT_RULE and name not in CASES and 'missing' not in case:
        return ['the live suite has no such case, so something is still missing']
    if name not in CASES:
        return ['the live suite has no such case'] if 'suite' in case else []
    if case.get('suite') != suite_rule(name):
        return [f'the live suite judges it by {suite_rule(name)}, not by {case.get("suite")}']
    return _contradictions(case) if 'fault' in case else []
