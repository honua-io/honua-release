#!/usr/bin/env python3
"""Run canonical installer parameter packages covering every supported template condition.

Supports preflight coverage verification, isolated single-package install/verify/delete via
native_ecs_lifecycle.qualify_installation, lock-free journal cleanup, and fail-closed merge into
honua.gate-case-results/v1 for every-template-condition.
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
from launch_stack_https import HttpsObservationError, observe_hardened_https, observe_readiness_https
from launch_stack_observations import ObservationError, one, require, stack_template, task_definition
from native_ecs_attempt import StackAttempt, describe_with_retry, open_attempt
from native_ecs_lifecycle import (
    QualificationRun, ReadinessWait, qualify_installation, teardown_owned_attempt,
)
from parameter_package_coverage import (
    CATALOG_PATH, CATALOG_SCHEMA, ConditionCoverage, ParameterPackage, ResolvedPackage,
    check_condition_coverage, evaluate_package, load_canonical_packages,
    parameter_driven_conditions, pin_candidate_image_overrides, resolve_package, resolve_packages,
)
from parameter_package_results import (
    CASE_ID, CASE_RESULTS_SCHEMA, FAILED, PACKAGE_RESULT_SCHEMA, PASSED, PREFLIGHT_SCHEMA, PRODUCER,
    MergeInput, build_parser, load_package_results, merge_package_results, package_result,
    preflight_result, read_optional_json, write_json,
)
from round_receipts import packaged_template_sha256
from run_launch_stack_qualification import (
    CONSOLE_READY_ATTEMPTS, CONSOLE_READY_POLL_SECONDS, DEFAULT_ADMIN_EMAIL,
    _StrictHttpsTransport, probe_console_ready,
)

DEFAULT_READINESS_ATTEMPTS = 20
DEFAULT_READINESS_POLL_SECONDS = 15.0
RECOVERABLE_ERRORS = (
    ObservationError, HttpsObservationError, AwsCommandError, TemplateError, ValueError, KeyError, OSError,
)

__all__ = [
    'CATALOG_PATH', 'CATALOG_SCHEMA', 'CASE_ID', 'CASE_RESULTS_SCHEMA', 'FAILED',
    'PACKAGE_RESULT_SCHEMA', 'PASSED', 'PREFLIGHT_SCHEMA', 'PRODUCER', 'ConditionCoverage',
    'MergeInput', 'PackageDeps', 'PackageStackConfig', 'ParameterPackage', 'ResolvedPackage',
    'RunSpec', 'StackAttempt', 'check_condition_coverage', 'cleanup_started_packages',
    'evaluate_package', 'load_canonical_packages', 'main', 'merge_package_results', 'open_attempt',
    'parameter_driven_conditions', 'resolve_package', 'resolve_packages', 'run_one_package',
    'run_parameter_packages', 'run_preflight',
]


def _default_probe_https(origin: str, connect_host: str | None) -> dict:
    with _StrictHttpsTransport(connect_host) as transport:
        return observe_hardened_https(transport, origin)


def _default_probe_readiness(origin: str, connect_host: str | None) -> dict:
    with _StrictHttpsTransport(connect_host) as transport:
        return observe_readiness_https(transport, origin)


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
    probe_https: Callable[[str, str | None], dict] | None = _default_probe_https
    probe_readiness: Callable[[str, str | None], dict] | None = _default_probe_readiness
    readiness_wait: ReadinessWait = field(
        default_factory=lambda: ReadinessWait(DEFAULT_READINESS_ATTEMPTS, DEFAULT_READINESS_POLL_SECONDS, time.sleep),
    )
    https_wait: ReadinessWait = field(
        default_factory=lambda: ReadinessWait(CONSOLE_READY_ATTEMPTS, CONSOLE_READY_POLL_SECONDS, time.sleep),
    )
    packages: Sequence[ParameterPackage] | None = None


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


def _stack_maps(stack: dict) -> tuple[dict[str, str], dict[str, str]]:
    outputs = {str(item.get('OutputKey')): str(item.get('OutputValue', '')) for item in stack.get('Outputs') or []}
    params = {str(item.get('ParameterKey')): str(item.get('ParameterValue', '')) for item in stack.get('Parameters') or []}
    return outputs, params


def _verify_sign_in_and_console(stack: dict, resolved: ResolvedPackage, conditions: Mapping[str, bool]) -> None:
    outputs, params = _stack_maps(stack)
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


def _probe_connect_host(stack: dict, package_name: str) -> str | None:
    outputs, params = _stack_maps(stack)
    if not params.get('DomainNames') or params.get('HostedZoneId'):
        return None
    cf_domain = outputs.get('CloudFrontDomain', '').strip()
    require(bool(cf_domain), f'{package_name}: custom domain without HostedZoneId requires CloudFrontDomain output')
    return cf_domain


def _verify_package_journey(aws: Any, stack_id: str, target: tuple[ResolvedPackage, ExecutionContext]) -> None:
    resolved, ctx = target
    deployed = aws('cloudformation', 'get-template', '--stack-name', stack_id, '--template-stage', 'Original')
    packaged_template_sha256(deployed, ctx.run_spec.template_bytes)
    stack = one(describe_with_retry(aws, stack_id).get('Stacks'), f'{resolved.spec.name}: missing stack')
    _verify_sign_in_and_console(stack, resolved, ctx.conditions)
    if ctx.conditions.get('MaintenanceTasks') or not ctx.conditions.get('ProtectionEnforcing'):
        return
    console_deployed = bool(ctx.conditions.get('Console') and ctx.conditions.get('ConsoleDeploy', True))
    probe_fn = ctx.deps.probe_https if console_deployed else ctx.deps.probe_readiness
    if probe_fn is None:
        return
    origin = extract_frontend_origin(stack)
    connect_host = _probe_connect_host(stack, resolved.spec.name)
    probe_console_ready(lambda url: probe_fn(url, connect_host), origin, ctx.deps.https_wait)


def _observe_maintenance_stack(aws: Any, stack_id: str, expected_image: str) -> dict:
    stack = one(describe_with_retry(aws, stack_id).get('Stacks'), 'Missing maintenance stack')
    declared = task_definition(stack_template(aws, stack_id), stack)['declaredImage']
    require(declared == expected_image, 'Maintenance task image differs from candidate')
    return {'declaredImage': declared, 'completedAt': stack.get('LastUpdatedTime') or stack.get('CreationTime')}


def _execute_package(resolved: ResolvedPackage, ctx: ExecutionContext) -> None:
    expected_image = resolved.parameters.get('ServerImageUri') or ctx.image_ref
    require(expected_image.endswith(f'@{ctx.server_digest}'),
            f'{resolved.spec.name}: ServerImageUri digest differs from locked candidate')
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
    candidate = {
        'serverImage': expected_image, 'imageDigest': ctx.server_digest, 'platformDigests': ctx.platform_digests,
    }
    observe_installed = (
        (lambda sid: _observe_maintenance_stack(aws, sid, expected_image))
        if ctx.conditions.get('MaintenanceTasks') else None
    )
    run = QualificationRun(
        attempt=attempt,
        run_journey=lambda sid: _verify_package_journey(aws, sid, (resolved, ctx)),
        readiness_wait=ctx.deps.readiness_wait,
        observe_installed=observe_installed,
    )
    try:
        qualify_installation(aws, candidate, run)
    finally:
        if ctx.conditions.get('VaultLocked'):
            print(
                f'::warning::parameter-packages ({resolved.spec.name}): EnableVaultLock=true retains a '
                'compliance-locked backup vault; unlock with delete-backup-vault-lock-configuration '
                'and clean up via clean-gate-leftovers.yml within 7 days.',
                file=sys.stderr,
            )


def _account_for_coverage(resolved: Sequence[ResolvedPackage], run_spec: RunSpec, deps: PackageDeps) -> str:
    first = resolved[0]
    cfg = PackageStackConfig(
        region=first.spec.region, template_url=run_spec.template_url, cfn_role_arn=run_spec.cfn_role_arn,
        admin_email=first.admin_email, identity_provider=first.identity_provider, extra_parameters=first.parameters,
    )
    account, _ = deps.adapter_factory(cfg).scope()
    return account


def _load_template_and_pin(run_spec: RunSpec) -> tuple[dict, str, str, dict[str, str]]:
    image_ref, server_digest, platform_digests = _server_pin(json.loads(run_spec.lock_bytes))
    require_server_image(run_spec.template_bytes, server_digest, 'installer.qualificationPackage')
    template = parse_template_body(run_spec.template_bytes.decode('utf-8'))
    return template, image_ref, server_digest, platform_digests


def run_preflight(
    run_spec: RunSpec, deps: PackageDeps, packages: Sequence[ParameterPackage] | None = None,
) -> dict:
    lock_sha = sha256(run_spec.lock_bytes)
    try:
        catalog = load_canonical_packages() if packages is None else tuple(packages)
        require(bool(catalog), 'At least one parameter package is required')
        template, image_ref, server_digest, _ = _load_template_and_pin(run_spec)
        resolved = resolve_packages(catalog, run_spec.environ, f'{run_spec.run_id}-{run_spec.run_attempt}')
        pin_candidate_image_overrides(resolved, server_digest)
        account_id = _account_for_coverage(resolved, run_spec, deps)
        coverage = check_condition_coverage(template, resolved, (account_id, image_ref))
        require(coverage.has_default_sign_in, 'Parameter packages must include a default Cognito sign-in install')
        require(not coverage.uncovered,
                f'Uncovered template condition branches: {json.dumps(coverage.uncovered, sort_keys=True)}')
    except RECOVERABLE_ERRORS as err:
        return preflight_result(lock_sha, FAILED, str(err))
    detail = f'{len(resolved)} packages cover {len(coverage.required)} parameter-driven conditions'
    if coverage.untested:
        detail += f'; not tested: {", ".join(coverage.untested)}'
    return preflight_result(lock_sha, PASSED, detail, (len(coverage.required), [pkg.spec.name for pkg in resolved]))


def run_one_package(package_name: str, run_spec: RunSpec, deps: PackageDeps) -> dict:
    lock_sha = sha256(run_spec.lock_bytes)
    try:
        catalog = load_canonical_packages() if deps.packages is None else tuple(deps.packages)
        spec = one([item for item in catalog if item.name == package_name],
                   f'Unknown parameter package: {package_name}')
        template, image_ref, server_digest, platform_digests = _load_template_and_pin(run_spec)
        resolved = resolve_package(spec, run_spec.environ, f'{run_spec.run_id}-{run_spec.run_attempt}')
        pin_candidate_image_overrides([resolved], server_digest)
        account_id = _account_for_coverage([resolved], run_spec, deps)
        states = evaluate_package(template, resolved, (account_id, image_ref))
        ctx = ExecutionContext(run_spec, states, image_ref, server_digest, platform_digests, deps)
        _execute_package(resolved, ctx)
    except RECOVERABLE_ERRORS as err:
        return package_result(lock_sha, package_name, (FAILED, str(err)), run_spec.run_url)
    return package_result(lock_sha, package_name,
                          (PASSED, f'{package_name} installed, verified, and deleted'), run_spec.run_url)


def run_parameter_packages(
    run_spec: RunSpec, deps: PackageDeps, packages: Sequence[ParameterPackage] | None = None,
) -> dict:
    catalog = load_canonical_packages() if packages is None else tuple(packages)
    active_deps = PackageDeps(
        adapter_factory=deps.adapter_factory, probe_https=deps.probe_https,
        probe_readiness=deps.probe_readiness, readiness_wait=deps.readiness_wait,
        https_wait=deps.https_wait, packages=catalog,
    )
    preflight = run_preflight(run_spec, active_deps, catalog)
    if preflight['status'] != PASSED:
        return merge_package_results(
            run_spec.lock_bytes, run_spec.run_url,
            MergeInput('failure', 'skipped', preflight, {}, catalog),
        )
    package_docs = {pkg.name: run_one_package(pkg.name, run_spec, active_deps) for pkg in catalog}
    install_job = 'success' if all(doc['status'] == PASSED for doc in package_docs.values()) else 'failure'
    return merge_package_results(
        run_spec.lock_bytes, run_spec.run_url,
        MergeInput('success', install_job, preflight, package_docs, catalog),
    )


def _cleanup_one_journal(journal: Path, cfn_role_arn: str, deps: PackageDeps) -> str:
    record = json.loads(journal.read_text(encoding='utf-8'))
    cfg = PackageStackConfig(
        region=record['region'], template_url='', cfn_role_arn=cfn_role_arn,
        admin_email=DEFAULT_ADMIN_EMAIL, identity_provider=IdentityProviderConfig(), extra_parameters={},
    )
    aws = deps.adapter_factory(cfg)
    attempt = StackAttempt(journal, record['stackName'], record['account'], record['region'], record['attemptId'])
    with open_attempt(attempt, record['image']) as owned:
        teardown_owned_attempt(aws, owned)
    return record['stackName']


def cleanup_started_packages(journal_dir: Path, cfn_role_arn: str, deps: PackageDeps) -> list[str]:
    if not journal_dir.is_dir():
        return []
    return [_cleanup_one_journal(journal, cfn_role_arn, deps)
            for journal in sorted(journal_dir.glob('*.json'))
            if journal.with_suffix(f'{journal.suffix}.creating').exists()]


def _build_run_spec(args: argparse.Namespace, fetch: Callable[[str], bytes]) -> RunSpec:
    lock_bytes = args.lock.read_bytes()
    package = json.loads(lock_bytes)['installer']['qualificationPackage']
    files = verified_package(package, fetch, 'installer.qualificationPackage')
    return RunSpec(
        lock_bytes=lock_bytes, template_bytes=files[ENTRY_TEMPLATE], template_url=package['url'] + ENTRY_TEMPLATE,
        cfn_role_arn=os.environ.get('HONUA_GATE_CFN_ROLE_ARN', ''), run_id=os.environ.get('GITHUB_RUN_ID', '1'),
        run_attempt=os.environ.get('GITHUB_RUN_ATTEMPT', '1'), run_url=getattr(args, 'run_url', ''),
        journal_dir=getattr(args, 'journal_dir', Path('.')), environ=os.environ,
    )


def _run_fetch_command(args: argparse.Namespace, fetch: Callable[[str], bytes], deps: PackageDeps) -> int:
    try:
        run_spec = _build_run_spec(args, fetch)
    except RECOVERABLE_ERRORS as error:
        lock_sha = sha256(args.lock.read_bytes())
        doc = (preflight_result(lock_sha, FAILED, str(error)) if args.command == 'preflight'
               else package_result(lock_sha, args.package, (FAILED, str(error)), args.run_url))
        write_json(args.out, doc)
        print(f'::error::parameter-packages: {error}', file=sys.stderr)
        return 1
    doc = (run_preflight(run_spec, deps) if args.command == 'preflight'
           else run_one_package(args.package, run_spec, deps))
    write_json(args.out, doc)
    print(f'{args.command}: {doc["status"]} {doc["detail"]}'.rstrip())
    return 0 if doc['status'] == PASSED else 1


def main(
    argv: list[str] | None = None,
    fetch: Callable[[str], bytes] = anonymous_https_get,
    deps: PackageDeps | None = None,
) -> int:
    args = build_parser(__doc__).parse_args(argv)
    active_deps = deps or PackageDeps()
    if args.command == 'cleanup':
        cleanup_started_packages(args.journal_dir, os.environ.get('HONUA_GATE_CFN_ROLE_ARN', ''), active_deps)
        return 0
    if args.command == 'merge':
        lock_bytes = args.lock.read_bytes()
        result = merge_package_results(
            lock_bytes, args.run_url,
            MergeInput(
                args.preflight_job, args.install_job, read_optional_json(args.preflight),
                load_package_results(args.results_dir), load_canonical_packages(),
            ),
        )
        write_json(args.out, result)
        case = result['cases'][0]
        print(f'{case["id"]}: {case["status"]} {case["detail"]}'.rstrip())
        return 0 if case['status'] == PASSED else 1
    return _run_fetch_command(args, fetch, active_deps)


if __name__ == '__main__':
    raise SystemExit(main())
