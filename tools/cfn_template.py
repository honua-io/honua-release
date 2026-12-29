"""CloudFormation template parsing and intrinsic resolution for gate observations."""
from __future__ import annotations

from typing import Any

import yaml

NO_VALUE = object()
PASSTHROUGH_TAGS = frozenset({'Ref', 'Condition'})
ARN_REGION_INDEX = 3
MIN_ARN_PARTS = 4
PAIR_ARITY = 2
TRIPLE_ARITY = 3
INTRINSIC_KEYS = frozenset({
    'Ref', 'Condition', 'Fn::If', 'Fn::FindInMap',
    'Fn::Equals', 'Fn::Not', 'Fn::And', 'Fn::Or',
    'Fn::Contains', 'Fn::Select', 'Fn::Split', 'Fn::Join',
})
LOGIC_KEYS = frozenset({'Fn::Equals', 'Fn::Not', 'Fn::And', 'Fn::Or', 'Fn::Contains'})


class TemplateError(ValueError):
    """Raised when a CloudFormation template is malformed or an intrinsic fails."""


class _CfnTemplateLoader(yaml.SafeLoader):
    pass


def _construct_cfn_tag(loader: yaml.SafeLoader, tag_suffix: str, node: yaml.Node) -> Any:
    key = tag_suffix if tag_suffix in PASSTHROUGH_TAGS else f'Fn::{tag_suffix}'
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
        if tag_suffix == 'GetAtt' and isinstance(value, str) and '.' in value:
            return {key: value.split('.', 1)}
        return {key: value}
    if isinstance(node, yaml.SequenceNode):
        return {key: loader.construct_sequence(node)}
    if isinstance(node, yaml.MappingNode):
        return {key: loader.construct_mapping(node)}
    return None


_CfnTemplateLoader.add_multi_constructor('!', _construct_cfn_tag)


def parse_template_body(body: Any, error_message: str = 'Invalid stack template') -> dict:
    if isinstance(body, dict):
        document = body
    else:
        if not isinstance(body, str) or not body.strip():
            raise TemplateError(error_message)
        try:
            document = yaml.load(body, Loader=_CfnTemplateLoader)
        except yaml.YAMLError:
            raise TemplateError(error_message) from None
    if not isinstance(document, dict) or not isinstance(document.get('Resources'), dict):
        raise TemplateError(error_message)
    return document


def _pseudo_parameters(stack: dict) -> dict[str, str]:
    pseudo: dict[str, str] = {}
    if isinstance(stack.get('StackName'), str):
        pseudo['AWS::StackName'] = stack['StackName']
    stack_id = stack.get('StackId')
    if not isinstance(stack_id, str) or not stack_id:
        return pseudo
    pseudo['AWS::StackId'] = stack_id
    parts = stack_id.split(':')
    if stack_id.startswith('arn:') and len(parts) >= MIN_ARN_PARTS and parts[ARN_REGION_INDEX]:
        pseudo['AWS::Region'] = parts[ARN_REGION_INDEX]
    return pseudo


def _stack_parameters(template: dict, stack: dict | None) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for key, spec in (template.get('Parameters') or {}).items():
        if isinstance(spec, dict) and 'Default' in spec:
            params[key] = spec['Default']
    if not isinstance(stack, dict):
        return params
    for item in (stack.get('Parameters') or []):
        key = item.get('ParameterKey')
        if isinstance(key, str) and 'ParameterValue' in item:
            params[key] = item['ParameterValue']
    params.update(_pseudo_parameters(stack))
    return params


def _collect_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [text for item in value for text in _collect_strings(item)]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _collect_strings(item)]
    return []


def collect_nested_names(node: Any) -> list[str]:
    if isinstance(node, list):
        return [name for item in node for name in collect_nested_names(item)]
    if not isinstance(node, dict):
        return []
    names: list[str] = []
    for key, value in node.items():
        if key in ('Name', 'name'):
            names.extend(_collect_strings(value))
        elif isinstance(value, (dict, list)):
            names.extend(collect_nested_names(value))
    return names


def is_cfn_value_present(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if not isinstance(value, dict):
        return False
    ref = value.get('Ref')
    if isinstance(ref, str) and ref and ref != 'AWS::NoValue':
        return True
    get_att = value.get('Fn::GetAtt')
    if isinstance(get_att, list):
        return len(get_att) == PAIR_ARITY and all(isinstance(part, str) and bool(part) for part in get_att)
    if isinstance(get_att, str):
        return '.' in get_att
    imported = value.get('Fn::ImportValue')
    return isinstance(imported, str) and bool(imported.strip())


class TemplateContext:
    """Resolves CloudFormation parameters, conditions, mappings, and intrinsics."""

    def __init__(self, template: dict, stack: dict | None = None) -> None:
        self.template = template
        self.resources = template.get('Resources') if isinstance(template.get('Resources'), dict) else {}
        self.mappings = template.get('Mappings') if isinstance(template.get('Mappings'), dict) else {}
        self.conditions = template.get('Conditions') if isinstance(template.get('Conditions'), dict) else {}
        self.parameters = _stack_parameters(template, stack)
        self._cond_cache: dict[str, bool] = {}
        self._evaluating: set[str] = set()

    def resource(self, logical_id: str, expected_type: str | None = None) -> dict:
        entry = self.resources.get(logical_id)
        if not isinstance(entry, dict):
            raise TemplateError(f'Missing template resource {logical_id}')
        if expected_type is not None and entry.get('Type') != expected_type:
            raise TemplateError(f'Invalid template resource type for {logical_id}')
        return entry

    def resolved_properties(self, logical_id: str, expected_type: str | None = None) -> dict:
        raw_props = self.resource(logical_id, expected_type).get('Properties')
        if not isinstance(raw_props, dict):
            raise TemplateError(f'Missing properties on template resource {logical_id}')
        return self.resolve(raw_props)

    def eval_condition(self, name: str) -> bool:
        if name in self._cond_cache:
            return self._cond_cache[name]
        if name not in self.conditions or name in self._evaluating:
            raise TemplateError(f'Unknown or cyclic template condition {name}')
        self._evaluating.add(name)
        try:
            result = bool(self.resolve(self.conditions[name]))
        finally:
            self._evaluating.discard(name)
        self._cond_cache[name] = result
        return result

    def resolve(self, value: Any) -> Any:
        if isinstance(value, list):
            resolved = [self.resolve(item) for item in value]
            return [item for item in resolved if item is not NO_VALUE]
        if not isinstance(value, dict):
            return value
        if len(value) == 1:
            key, arg = next(iter(value.items()))
            if key in INTRINSIC_KEYS:
                return self._resolve_intrinsic(key, arg)
        return {k: v for k, raw in value.items() if (v := self.resolve(raw)) is not NO_VALUE}

    def _resolve_ref(self, arg: Any) -> Any:
        if arg == 'AWS::NoValue':
            return NO_VALUE
        if isinstance(arg, str) and arg in self.parameters:
            return self.parameters[arg]
        return {'Ref': arg}

    def _resolve_if(self, arg: Any) -> Any:
        if not isinstance(arg, list) or len(arg) != TRIPLE_ARITY or not isinstance(arg[0], str):
            raise TemplateError('Invalid Fn::If expression')
        branch = arg[1] if self.eval_condition(arg[0]) else arg[2]
        return self.resolve(branch)

    def _resolve_find_in_map(self, arg: Any) -> Any:
        if not isinstance(arg, list) or len(arg) != TRIPLE_ARITY:
            raise TemplateError('Invalid Fn::FindInMap expression')
        map_name, top_key, second_key = (self.resolve(part) for part in arg)
        mapping = self.mappings.get(map_name)
        top = mapping.get(top_key) if isinstance(mapping, dict) else None
        if not isinstance(top, dict) or second_key not in top:
            raise TemplateError('Unresolved Fn::FindInMap lookup')
        return self.resolve(top[second_key])

    def _resolve_logic(self, key: str, arg: Any) -> bool:
        if not isinstance(arg, list):
            raise TemplateError(f'Invalid {key} expression')
        if key == 'Fn::Equals' and len(arg) == PAIR_ARITY:
            return self.resolve(arg[0]) == self.resolve(arg[1])
        if key == 'Fn::Contains' and len(arg) == PAIR_ARITY and isinstance(arg[0], list):
            return self.resolve(arg[1]) in self.resolve(arg[0])
        if key == 'Fn::Not' and len(arg) == 1:
            return not bool(self.resolve(arg[0]))
        if key == 'Fn::And' and len(arg) >= PAIR_ARITY:
            return all(bool(self.resolve(item)) for item in arg)
        if key == 'Fn::Or' and len(arg) >= PAIR_ARITY:
            return any(bool(self.resolve(item)) for item in arg)
        raise TemplateError(f'Invalid {key} expression')

    def _resolve_string_op(self, key: str, arg: Any) -> Any:
        if not isinstance(arg, list) or len(arg) != PAIR_ARITY:
            raise TemplateError(f'Invalid {key} expression')
        first, second = self.resolve(arg[0]), self.resolve(arg[1])
        if key == 'Fn::Split' and isinstance(first, str) and first and isinstance(second, str):
            return second.split(first)
        if key == 'Fn::Select' and isinstance(second, list) and not isinstance(first, bool):
            try:
                idx = int(first)
            except (TypeError, ValueError):
                raise TemplateError(f'Invalid {key} expression') from None
            if 0 <= idx < len(second):
                return second[idx]
        if key == 'Fn::Join' and isinstance(first, str) and isinstance(second, list):
            return first.join(str(item) for item in second)
        raise TemplateError(f'Invalid {key} expression')

    def _resolve_intrinsic(self, key: str, arg: Any) -> Any:
        if key == 'Ref':
            return self._resolve_ref(arg)
        if key == 'Condition':
            if not isinstance(arg, str):
                raise TemplateError('Invalid Condition reference')
            return self.eval_condition(arg)
        if key == 'Fn::If':
            return self._resolve_if(arg)
        if key == 'Fn::FindInMap':
            return self._resolve_find_in_map(arg)
        if key in LOGIC_KEYS:
            return self._resolve_logic(key, arg)
        return self._resolve_string_op(key, arg)
