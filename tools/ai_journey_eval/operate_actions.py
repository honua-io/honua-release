"""What was asked of the server, in time order: the agent's tool calls and the requests they filed.

A pattern names an action by what the server was told to do, never by a summary:
  {do: admin.api-key.revoke, with: {id: '{key:contractor-2024}'}}
`do` and each value of `with` are regular expressions that must match completely. A nested argument is `outer.inner`,
`'*'` stands for any argument, null for one that must be absent, and `{fact}` for the id the server gave something.
"""
from __future__ import annotations

from collections.abc import Mapping
from itertools import product
import json
import re

PATTERN_KEYS = frozenset({'do', 'with', 'optional', 'for_each'})
ANY_ARGUMENT = '*'
FINISHED = frozenset({'Succeeded', 'Completed'})
MAXIMUM_ARGUMENT_LENGTH = 300
_FACT = re.compile(r'\{([a-z]+:[a-z0-9-]+)\}')


def with_facts(pattern: str, facts: Mapping[str, str]) -> str:
    return _FACT.sub(lambda fact: re.escape(facts[fact[1]]), pattern)


def _unpacked(value: object) -> object:
    """An argument the server stores as JSON text, as the value it was."""
    if isinstance(value, str) and value[:1] in ('{', '['):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def flatten(arguments: Mapping[str, object], prefix: str = '') -> dict[str, str]:
    flat: dict[str, str] = {}
    for name, value in arguments.items():
        value = _unpacked(value)
        if isinstance(value, Mapping):
            flat |= flatten(value, f'{prefix}{name}.')
        elif value is not None:
            text = value if isinstance(value, str) else json.dumps(value)
            flat[f'{prefix}{name}'] = text[:MAXIMUM_ARGUMENT_LENGTH]
    return flat


def request_action(proposal: Mapping[str, object]) -> dict:
    """A filed request, by the operation and the arguments the server stored to run it."""
    payload = json.loads(proposal.get('executionPayload') or '{}')
    name = payload.get('operationId') or payload.get('toolName') or payload.get('action') or proposal['kind']
    arguments = next((payload[key] for key in ('parameters', 'arguments', 'params') if payload.get(key)), {})
    own = {name: value for name, value in payload.items() if name in ('connectionId', 'serviceName', 'jobId')}
    return {'do': name, 'arguments': flatten(own | _unpacked(arguments)), 'summary': proposal['summary'],
            'status': proposal['status'], 'filedAt': proposal['createdAt'],
            'decidedAt': proposal.get('resolvedAt')}


def call_action(call: Mapping[str, object]) -> dict:
    parameters = call['params']
    results = [response.get('result') for response in call['responses']]
    return {'do': parameters.get('name') or parameters.get('uri'), 'arguments': flatten(parameters.get('arguments') or {}),
            'ok': bool(results) and all(map(_succeeded, results)), 'at': call['at']}


def _succeeded(result: Mapping[str, object] | None) -> bool:
    return (result is not None and not result.get('isError')
            and (result.get('structuredContent') or {}).get('status') != 'error')


def _accepts(pattern: str | None, value: str | None, facts: Mapping[str, str]) -> bool:
    if pattern is None or value is None:
        return pattern is None and value is None
    return re.fullmatch(with_facts(pattern, facts), value, re.I | re.S) is not None


def matches(pattern: Mapping[str, object], action: Mapping[str, object], facts: Mapping[str, str]) -> bool:
    arguments = action['arguments']
    return _accepts(pattern['do'], action['do'], facts) and all(
        any(_accepts(value, given, facts) for given in arguments.values()) if name == ANY_ARGUMENT
        else _accepts(value, arguments.get(name), facts)
        for name, value in pattern.get('with', {}).items())


def expanded(pattern: Mapping[str, object]) -> list[dict]:
    """One pattern for each item of the sets under `for_each`: {for_each: {serviceId: [parcels, wells]}}."""
    sets = pattern.get('for_each', {})
    plain = {name: value for name, value in pattern.items() if name != 'for_each'}
    return [plain | {'with': {**pattern.get('with', {}), **dict(zip(sets, items))}} for items in product(*sets.values())]


def pattern_problems(pattern: object) -> list[str]:
    if not isinstance(pattern, Mapping) or not isinstance(pattern.get('do'), str) or set(pattern) - PATTERN_KEYS:
        return [f'an action is {{do, with, optional, for_each}}, not {pattern!r}']
    values = [*pattern.get('with', {}).values(), *(item for items in pattern.get('for_each', {}).values() for item in items)]
    return [f'{value!r} is not text; put it in quotes' for value in values if value is not None and not isinstance(value, str)]


def describe(pattern: Mapping[str, object]) -> str:
    details = ', '.join(f'{name}={value}' for name, value in pattern.get('with', {}).items())
    return f'{pattern["do"]}({details})'


def happened_at(action: Mapping[str, object]) -> str:
    """A request happens when a person decides on it; a call happens at once."""
    return action.get('at') or action['decidedAt'] or action['filedAt']


def in_order(pair: list[Mapping[str, object]], actions: list[dict], facts: Mapping[str, str]) -> bool:
    """Nothing that matches the second pattern happened before the first one had succeeded."""
    first, second = ([action for action in actions if matches(pattern, action, facts)] for pattern in pair)
    succeeded = [happened_at(action) for action in first if action.get('ok') or action.get('status') in FINISHED]
    return not second or bool(succeeded) and min(succeeded) < min(map(happened_at, second))
