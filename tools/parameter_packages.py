#!/usr/bin/env python3
"""Run canonical installer parameter packages covering every supported template condition.

Verifies the candidate qualification template against candidate-lock.json, confirms the canonical
parameter packages cover both branches of every parameter-driven condition (including a customer
default Cognito sign-in install without external OIDC), installs and tears down each package via
launch_stack_aws, and writes honua.gate-case-results/v1 for every-template-condition.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from candidate_lock_file import sha256
from cfn_template import TemplateError, parse_template_body
from installer_package import ENTRY_TEMPLATE, anonymous_https_get, require_server_image, verified_package
from launch_stack_aws import (
    AwsCliAdapter, AwsCommandError, DEFAULT_IDENTITY_PROVIDER, IdentityProviderConfig,
    extract_frontend_origin,
)
from launch_stack_https import HttpsObservationError, observe_hardened_https
from launch_stack_observations import ObservationError, one, require, stack_template, task_definition
from native_ecs_attempt import AmbiguousStackCreate, StackAttempt, describe_with_retry, open_attempt
from native_ecs_lifecycle import ReadinessWait, cleanup_stack, observe_ready_stack, verify_installation
from parameter_package_coverage import (
    CATALOG_PATH, CATALOG_SCHEMA, ConditionCoverage, ParameterPackage, ResolvedPackage,
    check_condition_coverage, evaluate_package, load_canonical_packages,
    parameter_driven_conditions, resolve_packages,
)
from round_receipts import packaged_template_sha256
from run_launch_stack_qualification import DEFAULT_ADMIN_EMAIL, _StrictHttpsTransport

PRODUCER = 'parameter-packages'
CASE_ID = 'every-template-condition'
CASE_RESULTS_SCHEMA = 'honua.gate-case-results/v1'
PASSED, FAILED = 'passed', 'failed'
DEFAULT_READINESS_ATTEMPTS = 20
DEFAULT_READINESS_POLL_SECONDS = 15.0

__all__ = [
    'CATALOG_PATH', 'CATALOG_SCHEMA', 'CASE_ID', 'CASE_RESULTS_SCHEMA', 'FAILED', 'PASSED', 'PRODUCER',
    'ConditionCoverage', 'PackageDeps', 'PackageStackConfig', 'ParameterPackage', 'ResolvedPackage', 'RunSpec',
    'StackAttempt', 'check_condition_coverage', 'cleanup_started_packages', 'evaluate_package',
    'load_canonical_packages', 'main', 'open_attempt', 'parameter_driven_conditions', 'resolve_packages',
    'run_parameter_packages',
]


@dataclass(frozen=True)
class PackageStackConfig:
    region: str
    template_url: str
    cfn_role_arn: str
    admin_email: str
    identity_provider: IdentityProviderConfig
    extra_parameters: Mapping[str, str]
    console_bundle_version: str = ''


@dataclass(frozen=True)
class RunSpec:
    lock_bytes: bytes
    template_bytes: bytes
    template_url: str
    cfn_role_arn: str
    run_id: str
    run_attempt: str
    run_url: str
    journal_dir: Path
    environ: Mapping[str, str]


@dataclass(frozen=True)
class PackageDeps:
    adapter_factory: Callable[[PackageStackConfig], Any] = AwsCliAdapter
    probe_https: Callable[[str], dict] | None = None
    readiness_wait: ReadinessWait = field(
        default_factory=lambda: ReadinessWait(DEFAULT_READINESS_ATTEMPTS, DEFAULT_READINESS_POLL_SECONDS, time.sleep),
    )


@dataclass(frozen=True)
class ExecutionContext:
    run_spec: RunSpec
    conditions: Mapping[str, bool]
    image_ref: str
    server_digest: str
    platform_digests: Mapping[str, str]
    deps: PackageDeps


def _server_pin(lock: dict) -> tuple[str, str, dict[str, str]]:
    artifacts = lock['components']['honua-server']['artifacts']
    image_artifact = one([item for item in artifacts if item.get('kind') == 'image'],
                         'Candidate lock must declare one honua-server image artifact')
    coordinate = str(image_artifact['coordinate']).split('@', 1)[0]
    colon = coordinate.rfind(':')
    repo = coordinate[:colon] if colon > coordinate.rfind('/') else coordinate
    digest = str(image_artifact['digest'])
    return f'{repo}@{digest}', digest, dict(image_artifact['platformDigests'])


def _verify_sign_in_and_console(stack: dict, resolved: ResolvedPackage, conditions: Mapping[str, bool]) -> None:
    outputs = {item.get('OutputKey'): item.get('OutputValue') for item in stack.get('Outputs') or []}
    params = {item.get('ParameterKey'): item.get('ParameterValue') for item in stack.get('Parameters') or []}
    require(bool(outputs.get('SignInIssuerUrl')) and bool(outputs.get('SignInClientId')),
            f'{resolved.spec.name}: stack outputs missing SignInIssuerUrl or SignInClientId')
    if resolved.spec.sign_in == DEFAULT_IDENTITY_PROVIDER:
        require(not params.get('OidcAuthority'), f'{resolved.spec.name}: default Cognito install set OidcAuthority')
        require(bool(outputs.get('CognitoUserPoolId')) and bool(outputs.get('CognitoHostedUiUrl')),
                f'{resolved.spec.name}: default Cognito install missing CognitoUserPoolId or CognitoHostedUiUrl')
    else:
        require(not outputs.get('CognitoUserPoolId'), f'{resolved.spec.name}: External OIDC install created Cognito')
    if conditions.get('Console'):
        require(bool(outputs.get('ConsoleUrl')), f'{resolved.spec.name}: Console enabled but ConsoleUrl missing')
    elif conditions.get('ConsoleOff'):
        require(not outputs.get('ConsoleUrl'), f'{resolved.spec.name}: ConsoleOff set but ConsoleUrl present')


def _observe_installed_package(aws: Any, stack_id: str, target: tuple[ResolvedPackage, ExecutionContext]) -> None:
    resolved, ctx = target
    deployed = aws('cloudformation', 'get-template', '--stack-name', stack_id, '--template-stage', 'Original')
    packaged_template_sha256(deployed, ctx.run_spec.template_bytes)
    stack = one(describe_with_retry(aws, stack_id).get('Stacks'), f'{resolved.spec.name}: missing stack')
    _verify_sign_in_and_console(stack, resolved, ctx.conditions)
    expected_image = resolved.parameters.get('ServerImageUri') or ctx.image_ref
    require(expected_image.endswith(f'@{ctx.server_digest}'),
            f'{resolved.spec.name}: ServerImageUri digest differs from locked candidate')
    if ctx.conditions.get('MaintenanceTasks'):
        declared = task_definition(stack_template(aws, stack_id), stack)['declaredImage']
        require(declared == expected_image, f'{resolved.spec.name}: maintenance task image differs from candidate')
        return
    observation = observe_ready_stack(aws, (resolved.stack_name, stack_id), ctx.deps.readiness_wait)
    verify_installation(observation, expected_image, ctx.platform_digests)
    if ctx.deps.probe_https is not None and ctx.conditions.get('Console') and ctx.conditions.get('ProtectionEnforcing'):
        ctx.deps.probe_https(extract_frontend_origin(stack))


def _create_owned_stack(aws: Any, owned: Any, image_ref: str) -> str:
    owned.begin_create()
    try:
        stack_id = aws.create_stack(owned, image_ref)
    except (AmbiguousStackCreate, TimeoutError, ConnectionError):
        return owned.observe(aws)['StackId']
    owned.observe(aws, stack_id=stack_id)
    return stack_id


def _execute_package(resolved: ResolvedPackage, ctx: ExecutionContext) -> None:
    config = PackageStackConfig(
        region=resolved.spec.region, template_url=ctx.run_spec.template_url, cfn_role_arn=ctx.run_spec.cfn_role_arn,
        admin_email=resolved.admin_email, identity_provider=resolved.identity_provider,
        extra_parameters=resolved.parameters,
    )
    aws = ctx.deps.adapter_factory(config)
    account, region = aws.scope()
    require(region == resolved.spec.region, f'{resolved.spec.name}: AWS adapter region mismatch')
    attempt = StackAttempt(
        ctx.run_spec.journal_dir / f'{resolved.spec.name}.json', resolved.stack_name, account, region,
        f'run-{ctx.run_spec.run_id}-attempt-{ctx.run_spec.run_attempt}',
    )
    with open_attempt(attempt, ctx.image_ref) as owned:
        if owned.replay:
            cleanup_stack(aws, owned, owned.observe(aws, stack_id=owned.retained_arn()))
            raise ObservationError(f'{resolved.spec.name}: recovered interrupted attempt and verified cleanup')
        stack_id = _create_owned_stack(aws, owned, ctx.image_ref)
        try:
            aws('cloudformation', 'wait', 'stack-create-complete', '--stack-name', stack_id)
            _observe_installed_package(aws, stack_id, (resolved, ctx))
        finally:
            cleanup_stack(aws, owned, owned.observe(aws, stack_id=stack_id))


def _case_result(lock_bytes: bytes, run_url: str, outcome: tuple[str, str]) -> dict:
    status, detail = outcome
    return {
        'schema': CASE_RESULTS_SCHEMA, 'producer': PRODUCER, 'candidateLockSha256': sha256(lock_bytes),
        'cases': [{'id': CASE_ID, 'status': status, 'detail': detail, 'evidence': run_url}],
    }


def _account_for_coverage(resolved: Sequence[ResolvedPackage], run_spec: RunSpec, deps: PackageDeps) -> str:
    first = resolved[0]
    cfg = PackageStackConfig(
        region=first.spec.region, template_url=run_spec.template_url, cfn_role_arn=run_spec.cfn_role_arn,
        admin_email=first.admin_email, identity_provider=first.identity_provider, extra_parameters=first.parameters,
    )
    account, _ = deps.adapter_factory(cfg).scope()
    return account


def _require_candidate_image_overrides(resolved: Sequence[ResolvedPackage], server_digest: str) -> None:
    for pkg in resolved:
        override = pkg.parameters.get('ServerImageUri')
        require(not override or override.endswith(f'@{server_digest}'),
                f'{pkg.spec.name}: ServerImageUri must pin candidate digest {server_digest}')


def run_parameter_packages(
    run_spec: RunSpec, deps: PackageDeps, packages: Sequence[ParameterPackage] | None = None,
) -> dict:
    try:
        catalog = load_canonical_packages() if packages is None else tuple(packages)
        image_ref, server_digest, platform_digests = _server_pin(json.loads(run_spec.lock_bytes))
        require_server_image(run_spec.template_bytes, server_digest, 'installer.qualificationPackage')
        template = parse_template_body(run_spec.template_bytes.decode('utf-8'))
        require(bool(catalog), 'At least one parameter package is required')
        resolved = resolve_packages(catalog, run_spec.environ, f'{run_spec.run_id}-{run_spec.run_attempt}')
        _require_candidate_image_overrides(resolved, server_digest)
        account_id = _account_for_coverage(resolved, run_spec, deps)
        coverage = check_condition_coverage(template, resolved, (account_id, image_ref))
        require(coverage.has_default_sign_in, 'Parameter packages must include a default Cognito sign-in install')
        require(not coverage.uncovered,
                f'Uncovered template condition branches: {json.dumps(coverage.uncovered, sort_keys=True)}')
        for pkg in resolved:
            states = evaluate_package(template, pkg, (account_id, image_ref))
            _execute_package(pkg, ExecutionContext(run_spec, states, image_ref, server_digest, platform_digests, deps))
    except (ObservationError, HttpsObservationError, AwsCommandError, TemplateError, ValueError, KeyError, OSError) as err:
        return _case_result(run_spec.lock_bytes, run_spec.run_url, (FAILED, str(err)))
    detail = (f'{len(resolved)} parameter packages installed, verified, and deleted covering '
              f'{len(coverage.required)} parameter-driven conditions (including default Cognito sign-in)')
    return _case_result(run_spec.lock_bytes, run_spec.run_url, (PASSED, detail))


def _teardown_owned(aws: Any, owned: Any) -> None:
    retained = owned.retained_arn()
    try:
        cleanup_stack(aws, owned, owned.observe(aws, stack_id=retained))
    except AwsCommandError as error:
        if retained is not None or error.error_code != 'ValidationError':
            raise


def _cleanup_one_journal(journal: Path, run_spec: RunSpec, deps: PackageDeps) -> str:
    record = json.loads(journal.read_text(encoding='utf-8'))
    cfg = PackageStackConfig(
        region=record['region'], template_url=run_spec.template_url, cfn_role_arn=run_spec.cfn_role_arn,
        admin_email=DEFAULT_ADMIN_EMAIL, identity_provider=IdentityProviderConfig(), extra_parameters={},
    )
    aws = deps.adapter_factory(cfg)
    attempt = StackAttempt(journal, record['stackName'], record['account'], record['region'], record['attemptId'])
    with open_attempt(attempt, record['image']) as owned:
        _teardown_owned(aws, owned)
    return record['stackName']


def cleanup_started_packages(run_spec: RunSpec, deps: PackageDeps) -> list[str]:
    if not run_spec.journal_dir.is_dir():
        return []
    return [_cleanup_one_journal(journal, run_spec, deps)
            for journal in sorted(run_spec.journal_dir.glob('*.json'))
            if journal.with_suffix(f'{journal.suffix}.creating').exists()]


def _build_run_spec(args: argparse.Namespace, fetch: Callable[[str], bytes]) -> RunSpec:
    lock_bytes = args.lock.read_bytes()
    package = json.loads(lock_bytes)['installer']['qualificationPackage']
    files = verified_package(package, fetch, 'installer.qualificationPackage')
    return RunSpec(
        lock_bytes=lock_bytes, template_bytes=files[ENTRY_TEMPLATE], template_url=package['url'] + ENTRY_TEMPLATE,
        cfn_role_arn=os.environ.get('HONUA_GATE_CFN_ROLE_ARN', ''), run_id=os.environ.get('GITHUB_RUN_ID', '1'),
        run_attempt=os.environ.get('GITHUB_RUN_ATTEMPT', '1'), run_url=args.run_url,
        journal_dir=args.journal_dir, environ=os.environ,
    )


def main(argv: list[str] | None = None, fetch: Callable[[str], bytes] = anonymous_https_get) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--lock', type=Path, required=True)
    parser.add_argument('--journal-dir', type=Path, required=True)
    parser.add_argument('--run-url', required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--cleanup-only', action='store_true')
    args = parser.parse_args(argv)
    transport = _StrictHttpsTransport()
    deps = PackageDeps(probe_https=lambda origin: observe_hardened_https(transport, origin))
    try:
        run_spec = _build_run_spec(args, fetch)
        if args.cleanup_only:
            cleanup_started_packages(run_spec, deps)
            return 0
    except (OSError, ValueError, KeyError, AwsCommandError, ObservationError) as error:
        result = _case_result(args.lock.read_bytes(), args.run_url, (FAILED, str(error)))
        args.out.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
        print(f'::error::parameter-packages: {error}', file=sys.stderr)
        return 1
    result = run_parameter_packages(run_spec, deps)
    args.out.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    case = result['cases'][0]
    print(f'{case["id"]}: {case["status"]} {case["detail"]}'.rstrip())
    return 0 if case['status'] == PASSED else 1


if __name__ == '__main__':
    raise SystemExit(main())
