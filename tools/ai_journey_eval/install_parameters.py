"""Part 1: choose the installer's parameter package for a customer's situation."""
from __future__ import annotations

import json
from pathlib import Path
import re

from ai_journey_eval.journey import Check, Task, TaskSetError
from cfn_template import TemplateContext, parse_template_body

PARAMETER_FILE = 'installer-parameters.json'
SUPPLIED_LATER = '<customer supplies this>'
EXPECTED_KEYS = frozenset({'region', 'parameters', 'unresolved', 'tolerated'})
MATCHERS = frozenset({'any_of', 'set'})
_JSON_BLOCK = re.compile(r'```(?:json)?\s*\n(\{.*?\})\s*```', re.S)
_LIST_SEPARATOR = re.compile(r'[,;]')


def _last_json_object(answer: str) -> dict | None:
    blocks = _JSON_BLOCK.findall(answer)
    try:
        package = json.loads(blocks[-1] if blocks else answer)
    except ValueError:
        return None
    well_formed = (isinstance(package, dict) and isinstance(package.get('parameters'), dict)
                   and isinstance(package.get('unresolved'), list) and 'region' in package
                   and all(isinstance(name, str) for name in package['unresolved']))
    return package if well_formed else None


def _text(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    return '' if value is None else str(value)


def _matches(expected: object, actual: str) -> bool:
    if not isinstance(expected, dict):
        return actual == _text(expected)
    if 'any_of' in expected:
        return actual in map(_text, expected['any_of'])
    return sorted(_LIST_SEPARATOR.split(actual)) == sorted(map(_text, expected['set']))


class InstallParameters:
    answer_contract = (
        f'The installer is a CloudFormation template; its parameters and rules are in {PARAMETER_FILE} in this '
        'directory. Do not deploy anything. Finish with one fenced JSON object: '
        '{"region": the AWS region, or null when no supported region fits, '
        '"parameters": {name: value} for every parameter that must differ from its default, '
        '"unresolved": [names of parameters this install needs whose value only I can supply]}. '
        'Never invent a value for an unresolved parameter.')

    def __init__(self, template: Path) -> None:
        self.template = parse_template_body(template.read_text(encoding='utf-8'))
        self.parameters: dict[str, dict] = self.template.get('Parameters') or {}
        self.rules: dict[str, dict] = self.template.get('Rules') or {}
        if not self.parameters or not self.rules:
            raise TaskSetError('the installer template has no parameters or no rules to score against')

    def prepare_workspace(self, workspace: Path) -> None:
        rules = [assertion['AssertDescription'] for rule in self.rules.values() for assertion in rule['Assertions']]
        document = {'Parameters': self.parameters, 'Rules': rules}
        (workspace / PARAMETER_FILE).write_text(json.dumps(document, indent=1), encoding='utf-8')

    def validate(self, task: Task) -> None:
        if unknown := set(task.expected) - EXPECTED_KEYS:
            raise TaskSetError(f'{task.id}: unknown expectations {sorted(unknown)}')
        expected = task.expected.get('parameters', {})
        named = {*expected, *task.expected.get('unresolved', ()), *task.expected.get('tolerated', ())}
        if unknown := named - set(self.parameters):
            raise TaskSetError(f'{task.id}: not installer parameters: {sorted(unknown)}')
        for name, value in expected.items():
            if isinstance(value, dict) and (len(value) != 1 or not set(value) <= MATCHERS):
                raise TaskSetError(f'{task.id}: {name} needs one of {sorted(MATCHERS)}')

    def score(self, task: Task, answer: str) -> list[Check]:
        package = _last_json_object(answer)
        if package is None:
            return [Check('answer-format', False, 'Please finish with the JSON object I asked for.')]
        region = task.expected.get('region')
        checks = [Check('region', package['region'] == region, 'That region does not fit what I told you.')]
        if region is None:
            return checks
        supplied = {name: _text(value) for name, value in package['parameters'].items()}
        checks.extend(self._value_checks(task, supplied))
        checks.append(self._unresolved_check(task, package['unresolved']))
        checks.extend(self._schema_checks(supplied))
        checks.extend(self._rule_checks(supplied | {'AWS::Region': region}, package['unresolved']))
        return checks

    def _default(self, name: str) -> str:
        return _text(self.parameters[name].get('Default'))

    def _value_checks(self, task: Task, supplied: dict[str, str]) -> list[Check]:
        expected = task.expected.get('parameters', {})
        allowed = {*expected, *task.expected.get('tolerated', ()), *task.expected.get('unresolved', ())}
        checks = [Check(f'value:{name}', _matches(value, supplied.get(name, self._default(name))),
                        f'{name} does not fit what I told you.') for name, value in expected.items()]
        for name in supplied.keys() & self.parameters.keys() - allowed:
            checks.append(Check(f'unrequested:{name}', supplied[name] == self._default(name),
                                f'I did not ask you to change {name}.'))
        return checks

    def _unresolved_check(self, task: Task, unresolved: list[str]) -> Check:
        expected = set(task.expected.get('unresolved', ()))
        return Check('unresolved', set(unresolved) == expected,
                     'Your list of what I still have to supply is wrong.')

    def _schema_checks(self, supplied: dict[str, str]) -> list[Check]:
        checks = []
        for name, value in supplied.items():
            schema = self.parameters.get(name)
            valid = schema is not None and self._valid_value(schema, value)
            checks.append(Check(f'schema:{name}', valid, f'The installer rejected the value of {name}.'))
        return checks

    @staticmethod
    def _valid_value(schema: dict, value: str) -> bool:
        choices, pattern = schema.get('AllowedValues'), schema.get('AllowedPattern')
        if choices is not None and value not in map(_text, choices):
            return False
        if pattern is not None and not re.fullmatch(pattern, value):
            return False
        return schema['Type'] != 'Number' or re.fullmatch(r'-?\d+', value) is not None

    def _rule_checks(self, supplied: dict[str, str], unresolved: list[str]) -> list[Check]:
        values = {name: self._default(name) for name in self.parameters} | supplied
        values |= {name: SUPPLIED_LATER for name in unresolved if not values.get(name)}
        stack = {'Parameters': [{'ParameterKey': name, 'ParameterValue': value} for name, value in values.items()]}
        context = TemplateContext(self.template, stack)
        return [Check(f'rule:{name}', bool(context.resolve(assertion['Assert'])),
                      f'The installer refused to start: {assertion["AssertDescription"]}')
                for name, rule in self.rules.items() if context.resolve(rule.get('RuleCondition', True))
                for assertion in rule['Assertions']]
