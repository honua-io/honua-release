"""What the gate plan demands of a live fault case. `fault_proof` judges the observations against it."""
from __future__ import annotations

INSTALL_PARAMETERS = {'Availability': ('Standard', 'High'), 'Size': ('Small', 'Medium', 'Large')}
RULE_FIELDS = frozenset({'install', 'losses', 'minFaultSeconds', 'recovery', 'maxReadOutageSeconds', 'notice', 'event', 'jobMustFinish',
                         'repair', 'checks', 'provisional', 'writesStop',
                         'baselineSeconds', 'unconfirmed'})
REQUIRED_RULE_FIELDS = frozenset({'install', 'losses', 'minFaultSeconds', 'recovery', 'checks'})
COMPARISONS = ('min', 'max', 'same')
RECOVERY_FLAGS = ('onNewInstall', 'neverFails')
EFFECT_NAMES, EFFECT_NUMBERS, EFFECT_TEXTS = ('same', 'not', 'atLeast'), ('min',), ('startsWith', 'without')
JOB = 'the job'


def is_seconds(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < float('inf')


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _telling_problems(rule: dict) -> list[str]:
    causes = [rule[name] for name in ('notice', 'event') if name in rule]
    if len(causes) != 1 or not _is_text(causes[0]):
        return ['the rule must name one cause, either as the notice the operator gets or as the event that is only recorded']
    if 'event' in rule and rule.get('jobMustFinish') is not True:
        return ['only a job that must finish can heal without a notice to the operator']
    return []


def _recovery_problems(rule: dict) -> list[str]:
    recovery = rule['recovery']
    if not isinstance(recovery, dict) or not {'of', 'from'} <= set(recovery) <= {'of', 'from', 'maxSeconds', 'failureShare', *RECOVERY_FLAGS} \
            or not _is_text(recovery['of']) or recovery['from'] not in ('start', 'end'):
        return ['recovery must say what recovers, and whether its time counts from the start or the end of the fault']
    if 'maxSeconds' in recovery and not is_seconds(recovery['maxSeconds']):
        return ['recovery.maxSeconds must be a number of seconds']
    if any(recovery[flag] is not True for flag in RECOVERY_FLAGS if flag in recovery) or ('onNewInstall' in recovery and 'repair' not in rule):
        return [f'{list(RECOVERY_FLAGS)} can only be true, and only a repair leads to a new install']
    if 'jobMustFinish' in rule and (rule['jobMustFinish'] is not True or (recovery['of'], recovery['from']) != (JOB, 'start')):
        return [f'a job that must finish recovers as "{JOB}" from the start of the fault']
    return []


def _sampling_problems(rule: dict) -> list[str]:
    """What is sampled needs a clean time before the fault. What recovers when the fault ends must have failed until then."""
    recovery, sampled = rule['recovery'], 'jobMustFinish' not in rule and 'onNewInstall' not in rule['recovery']
    if ('baselineSeconds' in rule) != sampled or (sampled and (not is_seconds(rule['baselineSeconds']) or not rule['baselineSeconds'])):
        return ['baselineSeconds must say how long the service is watched before the fault, and only where one is sampled then']
    share = recovery.get('failureShare')
    if ('failureShare' in recovery) != (recovery['from'] == 'end') or (share is not None and (type(share) not in (int, float) or not 0 < share <= 1)):
        return ['recovery.failureShare must say which share of the requests fails until the fault ends, and only if recovery counts from there']
    return []


def _unconfirmed_problems(rule: dict) -> list[str]:
    known = {'failureShare'} & set(rule['recovery']) | {field for loss in rule['losses'].values() for part in ('before', 'effect') for field in loss.get(part, {})}
    listed = rule.get('unconfirmed')
    return [] if 'unconfirmed' not in rule or (_are_names(listed) and set(listed) <= known) \
        else [f'unconfirmed must list values that the rule has: {sorted(known)}']


def _check_problems(check: object) -> list[str]:
    if not isinstance(check, dict) or not _is_text(check.get('what')) or len(set(COMPARISONS) & set(check)) != 1 \
            or not set(check) <= {'what', 'during', 'of', *COMPARISONS}:
        return [f'a check needs what it counts and exactly one of {list(COMPARISONS)}']
    if any(type(check[name]) is not int or check[name] < 0 for name in ('min', 'max', 'of') if name in check) \
            or any(check[name] is not True for name in ('same', 'during') if name in check):
        return [f'the check "{check["what"]}" has a limit that cannot be compared']
    return []


def _repair_problems(repair: object) -> list[str]:
    if not isinstance(repair, dict) or not {'step', 'before', 'after'} <= set(repair) <= {'step', 'before', 'after', 'maxSeconds'} \
            or not all(_is_text(repair[name]) for name in ('step', 'before', 'after')) or repair['before'] == repair['after']:
        return ['a repair needs its documented step and the different states before and after it']
    return [] if is_seconds(repair.get('maxSeconds', 0)) else ['repair.maxSeconds must be a number of seconds']


def _install_problems(install: object) -> list[str]:
    if isinstance(install, dict) and install and all(value in INSTALL_PARAMETERS.get(name, ()) for name, value in install.items()):
        return []
    return [f'install must name the parameters of the install, from {INSTALL_PARAMETERS}']


def _is_expectation(expected: object, effect: dict) -> bool:
    if isinstance(expected, list):
        return bool(expected) and all(type(value) in (str, int) and value != '' for value in expected)
    if not isinstance(expected, dict) or len(expected) != 1:
        return False
    [(comparison, value)] = expected.items()
    return (comparison in EFFECT_NUMBERS and type(value) is int and value > 0) or (comparison in EFFECT_TEXTS and _is_text(value)) \
        or (comparison in EFFECT_NAMES and value in effect)


def _loss_problems(losses: object) -> list[str]:
    """Each loss needs an effect that tells it from the others."""
    if not isinstance(losses, dict) or not losses or not all(losses):
        return ['losses must name each fault with its effect']
    for name, loss in losses.items():
        parts = [loss[part] for part in ('before', 'effect') if part in loss] if isinstance(loss, dict) else []
        if not parts or not {'source', 'effect'} <= set(loss) <= {'source', 'before', 'effect'} or not _is_text(loss['source']) \
                or not all(isinstance(part, dict) and part for part in parts):
            return [f'the loss "{name}" needs the source and the effect that show it']
        fields = {field: expected for part in parts for field, expected in part.items()}
        if not all(_is_expectation(expected, fields) for expected in fields.values()):
            return [f'the loss "{name}" needs the source and the effect that show it']
    effects = [loss['effect'] for loss in losses.values()]
    return ['two losses have the same effect, so nobody could tell them apart'] if any(effects.count(effect) > 1 for effect in effects) else []


def _are_names(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(map(_is_text, value)) and len(set(value)) == len(value)


def rule_problems(rule: object) -> list[str]:
    """Why a rule in the plan cannot be judged."""
    if not isinstance(rule, dict) or not REQUIRED_RULE_FIELDS <= set(rule) <= RULE_FIELDS:
        return [f'a fault rule needs {sorted(REQUIRED_RULE_FIELDS)} and may have only {sorted(RULE_FIELDS)}']
    problems = _install_problems(rule['install']) + _telling_problems(rule) + _recovery_problems(rule)
    problems += [f'{name} must be a number of seconds' for name in ('minFaultSeconds', 'maxReadOutageSeconds')
                 if name in rule and not is_seconds(rule[name])]
    malformed = _loss_problems(rule['losses'])
    problems += malformed or _unconfirmed_problems(rule)
    if not problems:
        problems += _sampling_problems(rule)
    if 'provisional' in rule and not _are_names(rule['provisional']):
        problems.append('provisional must be a list of different names')
    if rule.get('writesStop', True) is not True:
        problems.append('writesStop can only be true')
    if not isinstance(rule['checks'], list):
        return [*problems, 'checks must be a list of checks']
    problems += [problem for check in rule['checks'] for problem in _check_problems(check)]
    return problems + (_repair_problems(rule['repair']) if 'repair' in rule else [])


def unready_problems(rule: dict) -> list[str]:
    """Why a case with this rule cannot be judged yet, so that the plan has to say what is missing."""
    measured = 'maxSeconds' in rule['recovery'] or 'neverFails' in rule['recovery']
    problems = [] if measured and 'maxSeconds' in rule.get('repair', {'maxSeconds': 0}) \
        else ['a fault case without a limit for its recovery and its repair is not ready to be judged']
    return problems + [f'the limit "{name}" is an estimate until a live run has measured it' for name in rule.get('provisional', ())] \
        + [f'the value "{name}" is unconfirmed until the first live run' for name in rule.get('unconfirmed', ())]
