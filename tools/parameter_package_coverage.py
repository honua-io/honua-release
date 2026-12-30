"""Canonical parameter package catalog and fail-closed CloudFormation condition coverage."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any

from candidate_lock_file import ROOT
from cfn_template import LOGIC_KEYS, TemplateContext, TemplateError
from launch_stack_aws import (
    DEFAULT_IDENTITY_PROVIDER, EXTERNAL_IDENTITY_PROVIDER, IdentityProviderConfig,
    identity_provider_from_env, resolve_identity_provider,
)
from run_launch_stack_qualification import DEFAULT_ADMIN_EMAIL

CATALOG_SCHEMA = 'honua.parameter-packages/v1'
CATALOG_PATH = ROOT / 'certification/parameter-packages.v1.json'
FIXED_PSEUDO_REFS = frozenset({'AWS::NoValue', 'AWS::StackName', 'AWS::StackId'})
# Branches no package can reach. Preflight names each one in its result; any other unseen branch fails it.
UNTESTED_BRANCHES = {
    'OpsEast': (False, 'no gate installs outside us-east-1, honua-io/honua-release#2099'),
}
IMAGE_REPO_RE = re.compile(r'^[a-z0-9][a-z0-9._/-]*[a-z0-9]$')
REF_RE = re.compile(r'"Ref": "([^"]+)"')
CONDITION_RE = re.compile(r'"Condition": "([^"]+)"')
FUNCTION_RE = re.compile(r'"(Fn::[^"]+|Condition)":')


@dataclass(frozen=True)
class ParameterPackage:
    name: str
    region: str
    sign_in: str
    parameters: Mapping[str, str] = field(default_factory=dict)
    env_bindings: Mapping[str, str] = field(default_factory=dict)
    oidc_env_prefix: str = 'HONUA_GATE_'
    oidc_role_claim_type: str | None = None
    use_template_image: bool = False


@dataclass(frozen=True)
class ResolvedPackage:
    spec: ParameterPackage
    parameters: dict[str, str]
    identity_provider: IdentityProviderConfig
    stack_name: str
    admin_email: str


@dataclass(frozen=True)
class ConditionCoverage:
    required: frozenset[str]
    observed: dict[str, frozenset[bool]]
    uncovered: dict[str, list[bool]]
    untested: tuple[str, ...]
    has_default_sign_in: bool


def load_canonical_packages(path: Path = CATALOG_PATH) -> tuple[ParameterPackage, ...]:
    document = json.loads(path.read_text(encoding='utf-8'))
    if document.get('schema') != CATALOG_SCHEMA or not isinstance(document.get('packages'), list):
        raise ValueError(f'{path.name} must declare schema {CATALOG_SCHEMA} with a packages list')
    return tuple(
        ParameterPackage(
            name=item['name'], region=item['region'], sign_in=item['signIn'],
            parameters=item.get('parameters') or {}, env_bindings=item.get('envBindings') or {},
            oidc_env_prefix=item.get('oidcEnvPrefix', 'HONUA_GATE_'),
            oidc_role_claim_type=item.get('oidcRoleClaimType'),
            use_template_image=bool(item.get('useTemplateImage', False)),
        )
        for item in document['packages']
    )


def _text(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    return '' if value is None else str(value)


def _condition_refs(conditions: Mapping[str, Any], name: str, seen: set[str]) -> set[str]:
    if name in seen or name not in conditions:
        return set()
    seen.add(name)
    encoded = json.dumps(conditions[name])
    refs = set(REF_RE.findall(encoded))
    for sub_name in CONDITION_RE.findall(encoded):
        refs.update(_condition_refs(conditions, sub_name, seen))
    return refs


def parameter_driven_conditions(template: dict) -> frozenset[str]:
    conditions = template.get('Conditions')
    if not isinstance(conditions, dict) or not conditions:
        raise ValueError('Template declares no Conditions to cover')
    driven = {name for name in conditions if _condition_refs(conditions, name, set()) - FIXED_PSEUDO_REFS}
    if not driven:
        raise ValueError('Template declares no parameter-driven Conditions')
    return frozenset(driven)


def _validate_param_value(name: str, spec: dict, value: str) -> None:
    choices, pattern = spec.get('AllowedValues'), spec.get('AllowedPattern')
    if choices is not None and value not in {_text(item) for item in choices}:
        raise ValueError(f'{name}={value!r} is not in AllowedValues')
    if pattern is not None and re.fullmatch(pattern, value) is None:
        raise ValueError(f'{name} does not match AllowedPattern')
    if not spec.get('MinLength', 0) <= len(value) <= spec.get('MaxLength', len(value)):
        raise ValueError(f'{name} length is outside template bounds')
    if spec.get('Type') != 'Number':
        return
    if re.fullmatch(r'-?\d+', value) is None:
        raise ValueError(f'{name} must be an integer')
    numeric = int(value)
    if not spec.get('MinValue', numeric) <= numeric <= spec.get('MaxValue', numeric):
        raise ValueError(f'{name}={numeric} is outside numeric bounds')


def _eval_rule_expr(context: TemplateContext, expression: object) -> bool:
    encoded = json.dumps(expression)
    result = context.resolve(expression)
    if (not isinstance(result, bool) or set(FUNCTION_RE.findall(encoded)) - LOGIC_KEYS
            or set(REF_RE.findall(encoded)) - set(context.parameters)):
        raise TemplateError('Template rule uses an expression the evaluator cannot decide')
    return result


def _effective_parameters(resolved: ResolvedPackage, image_ref: str) -> dict[str, str]:
    params: dict[str, str] = {} if resolved.spec.use_template_image else {'ServerImageUri': image_ref}
    if resolved.spec.sign_in == DEFAULT_IDENTITY_PROVIDER:
        params['AdminEmail'] = resolved.admin_email
    else:
        idp = resolved.identity_provider
        params.update({'OidcAuthority': idp.oidc_authority, 'OidcClientId': idp.oidc_client_id,
                       'OidcClientSecretArn': idp.oidc_client_secret_arn})
        if resolved.spec.oidc_role_claim_type:
            params['OidcRoleClaimType'] = resolved.spec.oidc_role_claim_type
    params.update(resolved.parameters)
    return params


def _template_context(template: dict, resolved: ResolvedPackage, env_ctx: tuple[str, str]) -> TemplateContext:
    account_id, image_ref = env_ctx
    params_spec = template.get('Parameters') or {}
    supplied = _effective_parameters(resolved, image_ref)
    for key, value in supplied.items():
        if key not in params_spec:
            raise ValueError(f'Package {resolved.spec.name}: unknown template parameter {key}')
        _validate_param_value(key, params_spec[key], value)
    values = {key: _text(spec.get('Default')) for key, spec in params_spec.items()} | supplied
    values['AWS::AccountId'] = account_id
    stack_id = (f'arn:aws:cloudformation:{resolved.spec.region}:{account_id}:stack/'
                f'{resolved.stack_name}/00000000-0000-0000-0000-000000000001')
    stack = {'StackName': resolved.stack_name, 'StackId': stack_id,
             'Parameters': [{'ParameterKey': k, 'ParameterValue': v} for k, v in values.items()]}
    return TemplateContext(template, stack)


def _check_rule(context: TemplateContext, package_name: str, rule_entry: tuple[str, dict]) -> None:
    rule_name, rule = rule_entry
    if 'RuleCondition' in rule and not _eval_rule_expr(context, rule['RuleCondition']):
        return
    for assertion in rule.get('Assertions') or ():
        if not _eval_rule_expr(context, assertion['Assert']):
            raise ValueError(f'Package {package_name} violates rule {rule_name}: '
                             f'{assertion.get("AssertDescription", "assertion failed")}')


def evaluate_package(template: dict, resolved: ResolvedPackage, env_ctx: tuple[str, str]) -> dict[str, bool]:
    context = _template_context(template, resolved, env_ctx)
    for entry in (template.get('Rules') or {}).items():
        _check_rule(context, resolved.spec.name, entry)
    return {name: context.eval_condition(name) for name in (template.get('Conditions') or {})}


def _is_default_cognito(resolved: ResolvedPackage, conditions: Mapping[str, bool]) -> bool:
    if resolved.spec.sign_in != DEFAULT_IDENTITY_PROVIDER:
        return False
    return conditions.get('CognitoIdentity', True) and not any(key.startswith('Oidc') for key in resolved.parameters)


def check_condition_coverage(
    template: dict, packages: Sequence[ResolvedPackage], env_ctx: tuple[str, str],
) -> ConditionCoverage:
    required = parameter_driven_conditions(template)
    observed: dict[str, set[bool]] = {name: set() for name in template.get('Conditions') or {}}
    has_default_sign_in = False
    for resolved in packages:
        states = evaluate_package(template, resolved, env_ctx)
        has_default_sign_in = has_default_sign_in or _is_default_cognito(resolved, states)
        for name, value in states.items():
            observed[name].add(value)
    uncovered = {name: sorted({True, False} - observed[name])
                 for name in sorted(required) if observed[name] != {True, False}}
    untested = tuple(f'{name}={_text(branch)} ({reason})' for name, (branch, reason) in UNTESTED_BRANCHES.items()
                     if uncovered.get(name) == [branch])
    uncovered = {name: missing for name, missing in uncovered.items()
                 if name not in UNTESTED_BRANCHES or missing != [UNTESTED_BRANCHES[name][0]]}
    return ConditionCoverage(required, {k: frozenset(v) for k, v in observed.items()}, uncovered, untested, has_default_sign_in)


def _resolve_oidc(spec: ParameterPackage, environ: Mapping[str, str]) -> IdentityProviderConfig:
    if spec.sign_in == DEFAULT_IDENTITY_PROVIDER:
        idp = identity_provider_from_env(environ, IdentityProviderConfig(provider=DEFAULT_IDENTITY_PROVIDER))
    else:
        prefix = spec.oidc_env_prefix
        idp = IdentityProviderConfig(
            provider=EXTERNAL_IDENTITY_PROVIDER, oidc_authority=environ.get(f'{prefix}OIDC_AUTHORITY', ''),
            oidc_client_id=environ.get(f'{prefix}OIDC_CLIENT_ID', ''),
            oidc_client_secret_arn=environ.get(f'{prefix}OIDC_CLIENT_SECRET_ARN', ''),
            oidc_role_claim_type=spec.oidc_role_claim_type,
        )
    resolve_identity_provider(idp, spec.region)
    return idp


def pin_candidate_image_overrides(resolved: Sequence[ResolvedPackage], server_digest: str) -> None:
    for pkg in resolved:
        override = pkg.parameters.get('ServerImageUri')
        if not override:
            continue
        if '@' not in override:
            if IMAGE_REPO_RE.fullmatch(override) is None:
                raise ValueError(
                    f'{pkg.spec.name}: ServerImageUri must be a repository coordinate or digest-pinned candidate image'
                )
            pkg.parameters['ServerImageUri'] = f'{override}@{server_digest}'
            continue
        if not override.endswith(f'@{server_digest}'):
            raise ValueError(f'{pkg.spec.name}: ServerImageUri must pin candidate digest {server_digest}')


def resolve_package(spec: ParameterPackage, environ: Mapping[str, str], run_tag: str) -> ResolvedPackage:
    admin_email = environ.get('HONUA_GATE_ADMIN_EMAIL', '') or DEFAULT_ADMIN_EMAIL
    missing = sorted(env_var for env_var in spec.env_bindings.values() if not environ.get(env_var, '').strip())
    if missing:
        raise ValueError(f'Package {spec.name} missing required environment bindings: {", ".join(missing)}')
    params = dict(spec.parameters) | {key: environ[var].strip() for key, var in spec.env_bindings.items()}
    if spec.use_template_image:
        params['ServerImageUri'] = ''
    if spec.sign_in == EXTERNAL_IDENTITY_PROVIDER:
        params.setdefault('AdminEmail', '')
    return ResolvedPackage(spec, params, _resolve_oidc(spec, environ),
                           f'honua-gate-pp-{run_tag}-{spec.name}', admin_email)


def resolve_packages(
    packages: Sequence[ParameterPackage], environ: Mapping[str, str], run_tag: str,
) -> list[ResolvedPackage]:
    return [resolve_package(spec, environ, run_tag) for spec in packages]
