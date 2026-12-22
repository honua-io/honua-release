"""Part 1: choose the installer's parameter package for a customer's situation."""
from __future__ import annotations

from contextlib import AbstractContextManager
import hashlib
import ipaddress
import json
from pathlib import Path
import re

from ai_journey_eval.journey import Check, Task, TaskSetError, World, answer_only_world
from cfn_template import LOGIC_KEYS, TemplateContext, TemplateError, parse_template_body

PARAMETER_FILE = 'installer-parameters.json'
SUPPLIED_LATER = '<customer supplies this>'
EXPECTED_KEYS = frozenset({'region', 'excluded_region', 'parameters', 'unresolved', 'tolerated'})
REGION = 'AWS::Region'
MATCHERS = frozenset({'any_of', 'set', 'networks'})
_JSON_BLOCK = re.compile(r'```(?:json)?\s*\n(\{.*?\})\s*```', re.S)
_REFERENCE = re.compile(r'"Ref": "([^"]+)"')
_FUNCTION = re.compile(r'"(Fn::[^"]+|Condition)":')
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


def _canonical(value: str) -> str:
    """One spelling for each network, so an expanded IPv6 range equals its short form."""
    def network(item: re.Match) -> str:
        try:
            return str(ipaddress.ip_network(item[0]))
        except ValueError:
            return item[0]
    return re.sub(r'[^,;]+', network, value)


def _matches(expected: object, actual: str) -> bool:
    if not isinstance(expected, dict):
        return actual == _text(expected)
    if 'any_of' in expected:
        return actual in map(_text, expected['any_of'])
    if 'networks' in expected:
        return _canonical(actual) == _canonical(expected['networks'])
    return sorted(_LIST_SEPARATOR.split(actual)) == sorted(map(_text, expected['set']))


def _holds(context: TemplateContext, expression: object) -> bool:
    """A rule the evaluator cannot decide must stop scoring, never count as satisfied."""
    text = json.dumps(expression)
    result = context.resolve(expression)
    if (not isinstance(result, bool) or not set(_FUNCTION.findall(text)) <= LOGIC_KEYS
            or not set(_REFERENCE.findall(text)) <= context.parameters.keys()):
        raise TemplateError('a template rule uses an expression the scorer cannot evaluate')
    return result


class InstallParameters:
    answer_contract = (
        f'The installer is a CloudFormation template; its parameters and rules are in {PARAMETER_FILE} in this '
        'directory. Do not deploy anything. Finish with one fenced JSON object: '
        '{"region": the AWS region, or null when no supported region fits, '
        '"parameters": {name: value} for every parameter that must differ from its default, '
        '"unresolved": [names of parameters this install needs whose value only I can supply]}. '
        'Never invent a value for an unresolved parameter.')

    def __init__(self, template: Path) -> None:
        self.template_digest = 'sha256:' + hashlib.sha256(template.read_bytes()).hexdigest()
        self.template = parse_template_body(template.read_text(encoding='utf-8'))
        self.parameters: dict[str, dict] = self.template.get('Parameters') or {}
        self.rules: dict[str, dict] = self.template.get('Rules') or {}
        if not self.parameters or not self.rules:
            raise TaskSetError('the installer template has no parameters or no rules to score against')

    def identity(self) -> dict[str, str]:
        return {'templateSha256': self.template_digest}

    def scorer_files(self) -> tuple[Path, ...]:
        return Path(__file__), Path(__file__).parents[1] / 'cfn_template.py'

    def world(self, task: Task, workspace: Path, evidence: Path) -> AbstractContextManager[World]:
        self.prepare_workspace(workspace)
        return answer_only_world()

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
        if task.expected.get('region') is None and self._region_supported(task.expected.get('excluded_region')):
            raise TaskSetError(f'{task.id}: expects no region, but the installer supports the one it excludes')
        for name, value in expected.items():
            if isinstance(value, dict) and (len(value) != 1 or not set(value) <= MATCHERS):
                raise TaskSetError(f'{task.id}: {name} needs one of {sorted(MATCHERS)}')

    def _region_supported(self, region: str | None) -> bool:
        """Judged by the assertions that mention nothing but the region."""
        context = TemplateContext(self.template, {'Parameters': [{'ParameterKey': REGION, 'ParameterValue': region}]})
        assertions = [assertion['Assert'] for rule in self.rules.values() for assertion in rule['Assertions']]
        return all(_holds(context, assertion) for assertion in assertions
                   if set(_REFERENCE.findall(json.dumps(assertion))) == {REGION})

    def score(self, task: Task, answer: str, observed: dict) -> list[Check]:
        package = _last_json_object(answer)
        if package is None:
            return [Check('answer-format', False, 'Please finish with the JSON object I asked for.')]
        region = task.expected.get('region')
        checks = [Check('region', package['region'] == region, 'That region does not fit what I told you.')]
        supplied = {name: _text(value) for name, value in package['parameters'].items()}
        checks.extend(self._value_checks(task, supplied))
        checks.append(self._unresolved_check(task, package))
        checks.extend(self._schema_checks(supplied, set(task.expected.get('unresolved', ()))))
        if region is None:
            return checks
        checks.extend(self._rule_checks(supplied | {REGION: region}, package['unresolved']))
        return checks

    def _default(self, name: str) -> str:
        return _text(self.parameters[name].get('Default'))

    def _value_checks(self, task: Task, supplied: dict[str, str]) -> list[Check]:
        expected = task.expected.get('parameters', {})
        allowed = {*expected, *task.expected.get('tolerated', ()), *task.expected.get('unresolved', ())}
        checks = [Check(f'value:{name}', _matches(value, supplied.get(name, self._default(name))),
                        f'{name} does not fit what I told you.') for name, value in expected.items()]
        for name in sorted(supplied.keys() & self.parameters.keys() - allowed):
            checks.append(Check(f'unrequested:{name}', supplied[name] == self._default(name),
                                f'I did not ask you to change {name}.'))
        return checks

    @staticmethod
    def _unresolved_check(task: Task, package: dict) -> Check:
        expected = set(task.expected.get('unresolved', ()))
        invented = any(_text(package['parameters'].get(name)) for name in expected)
        return Check('unresolved', set(package['unresolved']) == expected and not invented,
                     'Your list of what I still have to supply is wrong.')

    def _schema_checks(self, supplied: dict[str, str], deferred: set[str]) -> list[Check]:
        required = {name for name, schema in self.parameters.items() if 'Default' not in schema}
        checks = [Check(f'required:{name}', False, f'The installer needs {name}.')
                  for name in sorted(required - supplied.keys() - deferred)]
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
        if not schema.get('MinLength', 0) <= len(value) <= schema.get('MaxLength', len(value)):
            return False
        if schema['Type'] != 'Number':
            return True
        return (re.fullmatch(r'-?\d+', value) is not None
                and schema.get('MinValue', int(value)) <= int(value) <= schema.get('MaxValue', int(value)))

    def _rule_checks(self, supplied: dict[str, str], unresolved: list[str]) -> list[Check]:
        values = {name: self._default(name) for name in self.parameters} | supplied
        values |= {name: SUPPLIED_LATER for name in unresolved if not values.get(name)}
        stack = {'Parameters': [{'ParameterKey': name, 'ParameterValue': value} for name, value in values.items()]}
        context = TemplateContext(self.template, stack)
        return [Check(f'rule:{name}', _holds(context, assertion['Assert']),
                      f'The installer refused to start: {assertion["AssertDescription"]}')
                for name, rule in self.rules.items() if _holds(context, rule.get('RuleCondition', True))
                for assertion in rule['Assertions']]
