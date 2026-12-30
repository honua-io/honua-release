"""What a live fault case must show before it counts, whatever its own suite says about it.

The gate plan states the rule. The case result carries the proof. Something the proof leaves out counts against it."""
from __future__ import annotations

from release_promise_v2 import instant

SETTINGS = frozenset({'default', 'Small', 'High'})
RULE_FIELDS = frozenset({'setting', 'notice', 'event', 'holds', 'maxRecoverySeconds', 'maxReadOutageSeconds', 'jobsFinishAfter',
                         'documentedSteps'})
REQUIRED_RULE_FIELDS = frozenset({'setting', 'holds'})
EVENT_FIELDS = frozenset({'what', 'at', 'jobFinished', 'tookSeconds'})
PROOF_FIELDS = frozenset({'setting', 'notice', 'events', 'holds', 'recoverySeconds', 'readOutageSeconds', 'jobs', 'manualSteps',
                          'faultConfirmed', 'lostWrites'})
FINISHED = 'completed'


def _is_seconds(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < float('inf')


def _is_names(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(name, str) and name for name in value)


def _telling_problems(rule: dict) -> list[str]:
    causes = [rule[name] for name in ('notice', 'event') if name in rule]
    if len(causes) != 1 or not isinstance(causes[0], str) or not causes[0]:
        return ['the rule must name one cause, either as the notice the operator gets or as the event that is only recorded']
    if 'event' in rule and 'jobsFinishAfter' not in rule:
        return ['only a job that must finish can heal without a notice to the operator']
    return []


def rule_problems(rule: object) -> list[str]:
    """Why a rule in the plan cannot be judged."""
    if not isinstance(rule, dict) or not REQUIRED_RULE_FIELDS <= set(rule) <= RULE_FIELDS:
        return [f'a fault rule needs {sorted(REQUIRED_RULE_FIELDS)} and may have only {sorted(RULE_FIELDS)}']
    problems = []
    if rule['setting'] not in SETTINGS:
        problems.append(f'the setting must be one of {sorted(SETTINGS)}')
    problems += _telling_problems(rule)
    problems += [f'{name} must be a list of names' for name in ('holds', 'jobsFinishAfter', 'documentedSteps')
                 if name in rule and not _is_names(rule[name])]
    problems += [f'{name} must be a number of seconds' for name in ('maxRecoverySeconds', 'maxReadOutageSeconds')
                 if name in rule and not _is_seconds(rule[name])]
    return problems


def _over_limit(what: str, measured: object, limit: float) -> list[str]:
    if not _is_seconds(measured):
        return [f'{what} was not measured']
    return [f'{what} took {measured} s, over the limit of {limit} s'] if measured > limit else []


def _unfinished_jobs(rule: dict, proof: dict) -> list[str]:
    """A job that ended cleanly without finishing is as lost to the person who started it as any other."""
    jobs = proof.get('jobs') if isinstance(proof.get('jobs'), dict) else {}
    return [f'the job must finish after {loss}, but it ended {jobs.get(loss, "unknown")}'
            for loss in rule.get('jobsFinishAfter', ()) if jobs.get(loss) != FINISHED]


def _untold(rule: dict, proof: dict) -> list[str]:
    if proof.get('notice') == rule['notice']:
        return []
    return [f'the operator must be told "{rule["notice"]}", but was told "{proof.get("notice") or "nothing"}"']


def _event_problems(event: object, rule: dict) -> list[str]:
    if not isinstance(event, dict) or set(event) != EVENT_FIELDS:
        return [f'the recorded event must state {sorted(EVENT_FIELDS)}']
    problems = [] if event['what'] == rule['event'] else [f'the event names "{event["what"]}", not "{rule["event"]}"']
    if instant(event['at']) is None:
        problems.append('the event does not say when it happened')
    if event['jobFinished'] is not True:
        problems.append('the event does not say that the job finished')
    limit = rule.get('maxRecoverySeconds', float('inf'))
    return problems + _over_limit('the job in the event', event['tookSeconds'], limit)


def _unrecorded(rule: dict, proof: dict) -> list[str]:
    """Why somebody who asks could not see what healed itself, or why the operator was disturbed about it."""
    events = proof.get('events') if isinstance(proof.get('events'), dict) else {}
    problems = [f'after {loss}: {problem}' for loss in rule['jobsFinishAfter'] for problem in _event_problems(events.get(loss), rule)]
    if proof.get('notice') is not None:
        problems.append(f'the operator was told "{proof["notice"]}" about a fault that healed itself')
    return problems


def _undocumented_steps(rule: dict, proof: dict) -> list[str]:
    steps = proof.get('manualSteps')
    if not isinstance(steps, list):
        return ['the result does not say what people did by hand']
    return [f'somebody acted by hand: {step}' for step in steps if step not in rule.get('documentedSteps', ())]


def _failed_checks(rule: dict, proof: dict) -> list[str]:
    holds = proof.get('holds') if isinstance(proof.get('holds'), dict) else {}
    return [f'not shown: {name}' for name in rule['holds'] if holds.get(name) is not True]


def proof_problems(rule: dict, proof: object) -> list[str]:
    """Everything that keeps this proof from meeting the rule."""
    if not isinstance(proof, dict):
        return ['the result carries no proof of the fault and the recovery']
    problems = [f'unknown proof fields {unknown}'] if (unknown := sorted(set(proof) - PROOF_FIELDS)) else []
    if proof.get('faultConfirmed') is not True:
        problems.append('nothing confirms that the fault happened')
    if proof.get('setting') != rule['setting']:
        problems.append(f'it ran on the {proof.get("setting")} setting, not on {rule["setting"]}')
    if type(proof.get('lostWrites')) is not int or proof['lostWrites'] != 0:
        problems.append(f'acknowledged writes lost: {proof.get("lostWrites", "not counted")}')
    if 'maxRecoverySeconds' in rule:
        problems += _over_limit('recovery', proof.get('recoverySeconds'), rule['maxRecoverySeconds'])
    if 'maxReadOutageSeconds' in rule:
        problems += _over_limit('the longest stop of reads', proof.get('readOutageSeconds'), rule['maxReadOutageSeconds'])
    problems += _untold(rule, proof) if 'notice' in rule else _unrecorded(rule, proof)
    return problems + _unfinished_jobs(rule, proof) + _undocumented_steps(rule, proof) + _failed_checks(rule, proof)
