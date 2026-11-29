"""AWS CLI adapter and live Hardened/Redis-off checks for Launch Stack qualification."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import re
import subprocess
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from launch_stack_observations import ObservationError, one, require, server_container
from native_ecs_attempt import AmbiguousStackCreate, OwnedAttempt, RetryableStackRead, describe_with_retry

AWS_CMD_TIMEOUT_SECONDS = 3600
UNPROTECT_WAIT_ATTEMPTS = 60
UNPROTECT_POLL_SECONDS = 15
REQUIRED_PROTECTION = 'Contain'
REQUIRED_WATCHDOG_MODE = 'NotifyOnly'
REQUIRED_GATE_PREFIX = 'honua-gate'
DEFAULT_IDENTITY_PROVIDER = 'Cognito'
EXTERNAL_IDENTITY_PROVIDER = 'External'
IDENTITY_PROVIDERS = frozenset({DEFAULT_IDENTITY_PROVIDER, EXTERNAL_IDENTITY_PROVIDER})
ELASTICACHE_PREFIX = 'AWS::ElastiCache::'
REDIS_TOKEN = 'redis'
COMPLETE_STATUSES = frozenset({'CREATE_COMPLETE', 'UPDATE_COMPLETE'})
UPDATABLE_STACK_STATUSES = frozenset({'CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE'})
UPDATE_IN_PROGRESS_STATUSES = frozenset({'UPDATE_IN_PROGRESS', 'UPDATE_COMPLETE_CLEANUP_IN_PROGRESS'})
SKIP_UNPROTECT_STATUSES = frozenset({'ROLLBACK_COMPLETE', 'CREATE_FAILED', 'DELETE_IN_PROGRESS', 'DELETE_COMPLETE'})
STACK_CAPABILITIES = ('CAPABILITY_IAM', 'CAPABILITY_NAMED_IAM', 'CAPABILITY_AUTO_EXPAND')
UNPROTECT_OVERRIDES = {'Protection': 'Watch', 'DatabaseDeletionProtection': 'false'}
NO_UPDATES_MESSAGE = 'no updates are to be performed'
PROTECTED_STAGES = frozenset({'Contain', 'Strict'})
AWS_ERROR_CODE_RE = re.compile(r'An error occurred \(([^)]+)\)')
ACCOUNT_ID_RE = re.compile(r'^[0-9]{12}$')
OIDC_AUTHORITY_RE = re.compile(r'^https://[^\s,\x00-\x1f]+$')
OIDC_CLIENT_ID_RE = re.compile(r'^[^\s,\x00-\x1f]+$')
OIDC_SECRET_ARN_RE = re.compile(
    r'^arn:aws:secretsmanager:([a-z0-9-]+):[0-9]{12}:secret:[^\s,\x00-\x1f]+$',
)
RETRYABLE_AWS_CODES = frozenset({'Throttling', 'ThrottlingException', 'RequestLimitExceeded'})


@dataclass(frozen=True)
class IdentityProviderConfig:
    provider: str = ''
    oidc_authority: str = ''
    oidc_client_id: str = ''
    oidc_client_secret_arn: str = ''


def identity_provider_from_env(
    environ: Mapping[str, str], overrides: IdentityProviderConfig | None = None,
) -> IdentityProviderConfig:
    base = overrides or IdentityProviderConfig()
    return IdentityProviderConfig(
        provider=base.provider or environ.get('HONUA_GATE_IDENTITY_PROVIDER', ''),
        oidc_authority=base.oidc_authority or environ.get('HONUA_GATE_OIDC_AUTHORITY', ''),
        oidc_client_id=base.oidc_client_id or environ.get('HONUA_GATE_OIDC_CLIENT_ID', ''),
        oidc_client_secret_arn=(
            base.oidc_client_secret_arn or environ.get('HONUA_GATE_OIDC_CLIENT_SECRET_ARN', '')
        ),
    )


def _validate_external_oidc(idp: IdentityProviderConfig, region: str) -> None:
    oidc_values = (idp.oidc_authority, idp.oidc_client_id, idp.oidc_client_secret_arn)
    require(
        all(oidc_values),
        'External identity provider requires HONUA_GATE_OIDC_AUTHORITY, '
        'HONUA_GATE_OIDC_CLIENT_ID, and HONUA_GATE_OIDC_CLIENT_SECRET_ARN',
    )
    require(OIDC_AUTHORITY_RE.fullmatch(idp.oidc_authority), 'oidc_authority must be a valid https URL')
    require(
        OIDC_CLIENT_ID_RE.fullmatch(idp.oidc_client_id),
        'oidc_client_id must be a non-empty identifier without whitespace or commas',
    )
    secret_match = OIDC_SECRET_ARN_RE.fullmatch(idp.oidc_client_secret_arn)
    require(secret_match is not None, 'oidc_client_secret_arn must be a Secrets Manager secret ARN')
    require(secret_match.group(1) == region, 'oidc_client_secret_arn region must match stack region')


def resolve_identity_provider(idp: IdentityProviderConfig, region: str) -> str:
    any_oidc = any((idp.oidc_authority, idp.oidc_client_id, idp.oidc_client_secret_arn))
    if idp.provider:
        require(idp.provider in IDENTITY_PROVIDERS, 'identity_provider must be Cognito or External')
        provider = idp.provider
    else:
        provider = EXTERNAL_IDENTITY_PROVIDER if any_oidc else DEFAULT_IDENTITY_PROVIDER
    if provider == DEFAULT_IDENTITY_PROVIDER:
        require(not any_oidc, 'OIDC settings cannot be combined with IdentityProvider=Cognito')
        return DEFAULT_IDENTITY_PROVIDER
    _validate_external_oidc(idp, region)
    return EXTERNAL_IDENTITY_PROVIDER


class AwsCommandError(RuntimeError):
    """Sanitized AWS CLI failure carrying only service, operation, and error code."""

    def __init__(self, message: str, error_code: str = '') -> None:
        super().__init__(message)
        self.error_code = error_code


class NoStackUpdatesNeeded(AwsCommandError):
    """Sanitized CloudFormation signal that an UpdateStack request was a no-op."""


def parse_aws_error_code(stderr: str) -> str:
    match = AWS_ERROR_CODE_RE.search(stderr)
    return match.group(1) if match else ''


def _oidc_stack_parameters(config: Any) -> list[str]:
    idp = getattr(config, 'identity_provider', IdentityProviderConfig())
    if resolve_identity_provider(idp, config.region) != EXTERNAL_IDENTITY_PROVIDER:
        return []
    return [
        f'ParameterKey=IdentityProvider,ParameterValue={EXTERNAL_IDENTITY_PROVIDER}',
        f'ParameterKey=OidcAuthority,ParameterValue={idp.oidc_authority}',
        f'ParameterKey=OidcClientId,ParameterValue={idp.oidc_client_id}',
        f'ParameterKey=OidcClientSecretArn,ParameterValue={idp.oidc_client_secret_arn}',
    ]


def stack_parameters(config: Any, image: str) -> list[str]:
    params = [
        f'ParameterKey=Protection,ParameterValue={REQUIRED_PROTECTION}',
        f'ParameterKey=WatchdogMode,ParameterValue={REQUIRED_WATCHDOG_MODE}',
        f'ParameterKey=NamePrefix,ParameterValue={REQUIRED_GATE_PREFIX}',
        f'ParameterKey=BucketNamePrefix,ParameterValue={REQUIRED_GATE_PREFIX}',
        f'ParameterKey=ServerImageUri,ParameterValue={image}',
        f'ParameterKey=AdminEmail,ParameterValue={config.admin_email}',
    ]
    if config.console_bundle_version:
        params.append(f'ParameterKey=ConsoleBundleVersion,ParameterValue={config.console_bundle_version}')
    params.extend(_oidc_stack_parameters(config))
    return params


def _raise_aws_error(service: str, operation: str, stderr: str) -> None:
    code = parse_aws_error_code(stderr)
    if operation == 'describe-stacks' and code in RETRYABLE_AWS_CODES:
        raise RetryableStackRead(f'aws {service} {operation} transient error ({code})')
    is_noop_update = (
        service == 'cloudformation'
        and operation == 'update-stack'
        and code == 'ValidationError'
        and NO_UPDATES_MESSAGE in stderr.lower()
    )
    if is_noop_update:
        raise NoStackUpdatesNeeded(
            'aws cloudformation update-stack had no updates to perform', error_code=code,
        )
    detail = f' ({code})' if code else ''
    raise AwsCommandError(f'aws {service} {operation} failed{detail}', error_code=code)


class AwsJsonTransport:
    """Shared region-bound AWS CLI JSON transport that redacts stderr details."""

    def __init__(
        self, region: str, timeout: int = AWS_CMD_TIMEOUT_SECONDS, runner: Callable[..., Any] = subprocess.run,
    ) -> None:
        self._region = region
        self._timeout = timeout
        self._runner = runner

    def __call__(self, *command: str) -> dict:
        service, operation, *args = command
        argv = ['aws', '--region', self._region, '--output', 'json', '--no-cli-pager',
                service, operation, *args]
        try:
            result = self._runner(
                argv, capture_output=True, text=True, timeout=self._timeout, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise TimeoutError(f'aws {service} {operation} timed out') from error
        if result.returncode != 0:
            _raise_aws_error(service, operation, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else {}


class AwsCliAdapter:
    """Region-bound AWS CLI JSON adapter that never exposes account IDs or ARNs."""

    def __init__(self, config: Any, runner: Callable[..., Any] = subprocess.run) -> None:
        self._config = config
        self._transport = AwsJsonTransport(config.region, AWS_CMD_TIMEOUT_SECONDS, runner)
        self._account: str | None = None

    def prepare_delete(self, stack_id: str) -> None:
        disable_deletion_protection(self, stack_id)

    def scope(self) -> tuple[str, str]:
        if self._account is None:
            identity = self('sts', 'get-caller-identity')
            account = str(identity.get('Account', ''))
            require(ACCOUNT_ID_RE.fullmatch(account), 'Unable to determine caller account')
            self._account = account
        return self._account, self._config.region

    def create_stack(self, owned: OwnedAttempt, image: str) -> str:
        tags = [{'Key': 'HonuaGate', 'Value': 'true'}, *owned.tags]
        tag_args = [f'Key={tag["Key"]},Value={tag["Value"]}' for tag in tags]
        try:
            response = self(
                'cloudformation', 'create-stack',
                '--stack-name', owned.stack_name,
                '--template-url', self._config.template_url,
                '--role-arn', self._config.cfn_role_arn,
                '--capabilities', *STACK_CAPABILITIES,
                '--client-request-token', owned.token,
                '--tags', *tag_args,
                '--parameters', *stack_parameters(self._config, image),
            )
        except TimeoutError as error:
            raise AmbiguousStackCreate('CreateStack acknowledgement timed out') from error
        stack_id = response.get('StackId', '')
        require(isinstance(stack_id, str) and bool(stack_id), 'CreateStack returned no StackId')
        return stack_id

    def _cfn_role_args(self, service: str, operation: str, args: tuple[str, ...]) -> list[str]:
        needs_role = (
            service == 'cloudformation'
            and operation in ('delete-stack', 'update-stack')
            and '--role-arn' not in args
        )
        return ['--role-arn', self._config.cfn_role_arn] if needs_role else []

    def __call__(self, *command: str) -> dict:
        service, operation, *args = command
        extra = self._cfn_role_args(service, operation, tuple(args))
        return self._transport(service, operation, *args, *extra)


def verify_redis_off(aws: Any, summaries: list[dict]) -> None:
    for item in summaries:
        kind = str(item.get('ResourceType', ''))
        logical = str(item.get('LogicalResourceId', ''))
        require(not kind.startswith(ELASTICACHE_PREFIX) and REDIS_TOKEN not in logical.lower(),
                'Redis resource detected in stack; Launch Stack must be Redis-off')
    task_res = one([r for r in summaries if r.get('LogicalResourceId') == 'ServerTask'],
                   'Missing ServerTask stack resource')
    task_def = aws('ecs', 'describe-task-definition',
                   '--task-definition', task_res['PhysicalResourceId']).get('taskDefinition', {})
    container = server_container(task_def.get('containerDefinitions', []))
    names = [str(entry.get('name', '')) for entry in container.get('environment', [])]
    names.extend(str(entry.get('name', '')) for entry in container.get('secrets', []))
    require(all(REDIS_TOKEN not in name.lower() for name in names),
            'Redis configuration detected in ECS server task definition')


def _required_hardened_resources(summaries: list[dict]) -> dict[str, str]:
    required_types = (
        ('waf', 'AWS::WAFv2::WebACL'),
        ('distribution', 'AWS::CloudFront::Distribution'),
        ('database', 'AWS::RDS::DBInstance'),
        ('alb', 'AWS::ElasticLoadBalancingV2::LoadBalancer'),
    )
    found: dict[str, str] = {}
    for key, resource_type in required_types:
        matches = [r for r in summaries if r.get('ResourceType') == resource_type]
        entry = one(matches, f'Hardened profile requires {resource_type}')
        require(entry.get('ResourceStatus') in COMPLETE_STATUSES and entry.get('PhysicalResourceId'),
                f'Hardened resource {resource_type} is not complete')
        found[key] = entry['PhysicalResourceId']
    endpoints = [
        r for r in summaries
        if r.get('ResourceType') == 'AWS::EC2::VPCEndpoint' and r.get('ResourceStatus') in COMPLETE_STATUSES
    ]
    require(len(endpoints) > 0, 'Hardened profile requires active private VPC endpoints')
    return found


def verify_hardened_profile(aws: Any, stack: dict, summaries: list[dict]) -> None:
    resources = _required_hardened_resources(summaries)
    params = {p.get('ParameterKey'): p.get('ParameterValue') for p in stack.get('Parameters', [])}
    require(params.get('Protection') == REQUIRED_PROTECTION,
            'Stack Protection parameter must be Contain')
    outputs = {o.get('OutputKey'): o.get('OutputValue') for o in stack.get('Outputs', [])}
    if 'ProtectionStage' in outputs:
        require(outputs['ProtectionStage'] in PROTECTED_STAGES, 'Stack ProtectionStage is not hardened')
    db_resp = aws('rds', 'describe-db-instances', '--db-instance-identifier', resources['database'])
    db_instance = one(db_resp.get('DBInstances'), 'Missing RDS database instance')
    require(db_instance.get('DeletionProtection') is True, 'RDS DeletionProtection must be enabled')
    alb_resp = aws('elbv2', 'describe-load-balancers', '--load-balancer-arns', resources['alb'])
    alb = one(alb_resp.get('LoadBalancers'), 'Missing internal load balancer')
    require(alb.get('Scheme') == 'internal', 'Load balancer must be internal for Hardened profile')
    attrs = aws('elbv2', 'describe-load-balancer-attributes', '--load-balancer-arn', resources['alb'])
    attr_map = {a.get('Key'): a.get('Value') for a in attrs.get('Attributes', [])}
    require(attr_map.get('deletion_protection.enabled') == 'true',
            'ALB deletion protection must be enabled')
    dist = aws('cloudfront', 'get-distribution', '--id', resources['distribution']).get('Distribution', {})
    dist_cfg = dist.get('DistributionConfig', {})
    require(dist_cfg.get('Enabled') is True and bool(dist_cfg.get('WebACLId')),
            'CloudFront distribution must be enabled with an attached WAF WebACL')


def extract_frontend_origin(stack: dict) -> str:
    outputs = {o.get('OutputKey'): o.get('OutputValue') for o in stack.get('Outputs', [])}
    raw_url = outputs.get('HonuaUrl') or outputs.get('ConsoleUrl') or ''
    require(isinstance(raw_url, str) and raw_url.startswith('https://'),
            'Stack outputs must expose an HTTPS HonuaUrl or ConsoleUrl')
    parsed = urlsplit(raw_url)
    return f'{parsed.scheme}://{parsed.netloc}'


def _describe_stack(aws: Any, stack_id: str) -> dict:
    response = describe_with_retry(aws, stack_id)
    return one(response.get('Stacks'), 'Missing or ambiguous stack while disabling deletion protection')


def _is_unprotected(stack: dict) -> bool:
    params = {p.get('ParameterKey'): p.get('ParameterValue') for p in (stack.get('Parameters') or [])}
    return all(params.get(key) == value for key, value in UNPROTECT_OVERRIDES.items())


def _unprotect_parameters(stack: dict) -> list[str]:
    seen: set[str] = set()
    args: list[str] = []
    for param in (stack.get('Parameters') or []):
        key = str(param.get('ParameterKey', ''))
        if not key or key in seen:
            continue
        seen.add(key)
        entry = (
            f'ParameterKey={key},ParameterValue={UNPROTECT_OVERRIDES[key]}'
            if key in UNPROTECT_OVERRIDES
            else f'ParameterKey={key},UsePreviousValue=true'
        )
        args.append(entry)
    for key, value in UNPROTECT_OVERRIDES.items():
        if key not in seen:
            args.append(f'ParameterKey={key},ParameterValue={value}')
    return args


def _unprotect_tags(stack: dict) -> list[str]:
    tags: dict[str, str] = {}
    for item in (stack.get('Tags') or []):
        key = str(item.get('Key', ''))
        if key and not key.startswith('aws:'):
            tags[key] = str(item.get('Value', ''))
    tags['HonuaGate'] = 'true'
    return [f'Key={key},Value={value}' for key, value in tags.items()]


def _wait_for_unprotect_update(aws: Any, stack_id: str, sleep: Callable[[float], None]) -> dict:
    for attempt in range(1, UNPROTECT_WAIT_ATTEMPTS + 1):
        stack = _describe_stack(aws, stack_id)
        status = str(stack.get('StackStatus', ''))
        if status == 'UPDATE_COMPLETE':
            return stack
        require(
            status in UPDATE_IN_PROGRESS_STATUSES,
            f'Stack update to disable deletion protection failed ({status or "unknown"})',
        )
        if attempt < UNPROTECT_WAIT_ATTEMPTS:
            sleep(UNPROTECT_POLL_SECONDS)
    raise ObservationError('Timed out waiting for stack update to disable deletion protection')


def disable_deletion_protection(
    aws: Any, stack_id: str, sleep: Callable[[float], None] | None = None,
) -> None:
    wait_fn = time.sleep if sleep is None else sleep
    stack = _describe_stack(aws, stack_id)
    status = str(stack.get('StackStatus', ''))
    if status in UPDATE_IN_PROGRESS_STATUSES:
        stack = _wait_for_unprotect_update(aws, stack_id, wait_fn)
        status = str(stack.get('StackStatus', ''))
    if status in SKIP_UNPROTECT_STATUSES or _is_unprotected(stack):
        return
    require(
        status in UPDATABLE_STACK_STATUSES,
        f'Cannot disable deletion protection via CloudFormation update while stack is in {status or "unknown"}',
    )
    try:
        aws(
            'cloudformation', 'update-stack',
            '--stack-name', stack_id,
            '--use-previous-template',
            '--capabilities', *STACK_CAPABILITIES,
            '--tags', *_unprotect_tags(stack),
            '--parameters', *_unprotect_parameters(stack),
        )
    except NoStackUpdatesNeeded:
        return
    _wait_for_unprotect_update(aws, stack_id, wait_fn)
