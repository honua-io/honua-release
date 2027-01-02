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

from aws_refusals import REFUSAL_CODES, Refusal, named_refusal, refusal_kind
from gate_stack_protection import require_disposable_gate_stack, turn_off_termination_protection
from launch_stack_observations import ObservationError, one, require
from launch_stack_profile import (
    COMPLETE_STATUSES, ELASTICACHE_PREFIX, PROTECTED_STAGES, REDIS_TOKEN, REQUIRED_PROTECTION,
    unprotect_overrides, verify_hardened_profile, verify_redis_off,
)
from native_ecs_attempt import AmbiguousStackCreate, OwnedAttempt, RetryableStackRead, describe_with_retry

AWS_CMD_TIMEOUT_SECONDS = 3600
DISPOSABLE_STACK_ROLES = frozenset({'ephemeral-test', 'fis-harness'})
UNPROTECT_WAIT_ATTEMPTS = 60
UNPROTECT_POLL_SECONDS = 15
REQUIRED_GATE_PREFIX = 'honua-gate'
DEFAULT_IDENTITY_PROVIDER = 'Cognito'
# The gate identity provider is a Cognito user pool: it lists a user's groups, the administrators' among them, here.
GATE_ROLE_CLAIM = 'cognito:groups'
EXTERNAL_IDENTITY_PROVIDER = 'External'
IDENTITY_PROVIDERS = frozenset({DEFAULT_IDENTITY_PROVIDER, EXTERNAL_IDENTITY_PROVIDER})
UPDATABLE_STACK_STATUSES = frozenset({'CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE'})
UPDATE_IN_PROGRESS_STATUSES = frozenset({'UPDATE_IN_PROGRESS', 'UPDATE_COMPLETE_CLEANUP_IN_PROGRESS'})
SKIP_UNPROTECT_STATUSES = frozenset({'ROLLBACK_COMPLETE', 'CREATE_FAILED', 'DELETE_IN_PROGRESS', 'DELETE_COMPLETE'})
STACK_CAPABILITIES = ('CAPABILITY_IAM', 'CAPABILITY_NAMED_IAM', 'CAPABILITY_AUTO_EXPAND')
NO_UPDATES_MESSAGE = 'no updates are to be performed'
AWS_ERROR_CODE_RE = re.compile(r'An error occurred \(([^)]+)\)')
AWS_ERROR_TEXT_RE = re.compile(r'An error occurred \([^)]+\) when calling the \w+ operation(?: \([^)]*\))?:\s*(.+)', re.S)
AWS_ERROR_TEXT_CHARACTERS = 300
# Beyond the general redaction: values a validation error quotes, web addresses, and account ids inside a name.
AWS_ERROR_PRIVATE_RES = (
    re.compile(r"(?<=\bvalue )(?:'[^']*'|\"[^\"]*\")", re.I), re.compile(r'\bhttps?://[^\s\'",)]+', re.I),
    re.compile(r'(?<!\d)(?:\d{12}|\d{4}-\d{4}-\d{4})(?!\d)'))
# A validation error can quote the value that was sent, which these services take credentials in.
SERVICES_WITH_SECRET_INPUT = frozenset({'cognito-idp', 'secretsmanager', 'ssm'})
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
    oidc_role_claim_type: str | None = None


def identity_provider_from_env(
    environ: Mapping[str, str], overrides: IdentityProviderConfig | None = None,
) -> IdentityProviderConfig:
    base = overrides or IdentityProviderConfig()
    if base.provider == DEFAULT_IDENTITY_PROVIDER:
        return base
    return IdentityProviderConfig(
        provider=base.provider or environ.get('HONUA_GATE_IDENTITY_PROVIDER', ''),
        oidc_authority=base.oidc_authority or environ.get('HONUA_GATE_OIDC_AUTHORITY', ''),
        oidc_client_id=base.oidc_client_id or environ.get('HONUA_GATE_OIDC_CLIENT_ID', ''),
        oidc_client_secret_arn=(
            base.oidc_client_secret_arn or environ.get('HONUA_GATE_OIDC_CLIENT_SECRET_ARN', '')
        ),
        oidc_role_claim_type=base.oidc_role_claim_type,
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
    """Sanitized AWS CLI failure: service, operation, error code, and what AWS said, redacted."""

    def __init__(self, message: str, error_code: str = '', refusal: Refusal | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.refusal = refusal


class NoStackUpdatesNeeded(AwsCommandError):
    """Sanitized CloudFormation signal that an UpdateStack request was a no-op."""


def parse_aws_error_code(stderr: str) -> str:
    match = AWS_ERROR_CODE_RE.search(stderr)
    return match.group(1) if match else ''


def refusal_in(stderr: str, called: str) -> Refusal | None:
    return named_refusal(stderr, called) if parse_aws_error_code(stderr) in REFUSAL_CODES else None


def aws_error_text(service: str, stderr: str) -> str:
    """What AWS answered, fit for a public log. The CLI's own complaints are left out: they repeat the arguments."""
    match = AWS_ERROR_TEXT_RE.search(stderr)
    if match is None:
        return ''
    if service in SERVICES_WITH_SECRET_INPUT:
        return refusal_kind(match.group(1)) if parse_aws_error_code(stderr) in REFUSAL_CODES else ''
    return public_text(match.group(1))


def public_text(text: str) -> str:
    """The start of a text without private values, on one line."""
    # Imported here because the redaction's package itself imports this module.
    from gate_stack_evidence import REDACTED, redacted_text

    for pattern in AWS_ERROR_PRIVATE_RES:
        text = pattern.sub(REDACTED, text)
    text = ' '.join(redacted_text(text).split())
    return text if len(text) <= AWS_ERROR_TEXT_CHARACTERS else f'{text[:AWS_ERROR_TEXT_CHARACTERS]}...'


def _oidc_stack_parameters(config: Any) -> dict[str, str]:
    idp = getattr(config, 'identity_provider', IdentityProviderConfig())
    if resolve_identity_provider(idp, config.region) != EXTERNAL_IDENTITY_PROVIDER:
        return {}
    params = {
        'OidcAuthority': idp.oidc_authority,
        'OidcClientId': idp.oidc_client_id,
        'OidcClientSecretArn': idp.oidc_client_secret_arn,
    }
    claim = GATE_ROLE_CLAIM if idp.oidc_role_claim_type is None else idp.oidc_role_claim_type
    if claim:
        params['OidcRoleClaimType'] = claim
    return params


def _merge_extra_parameters(params: dict[str, str], extra: Mapping[str, str]) -> None:
    for key, value in extra.items():
        require(isinstance(key, str) and bool(key) and isinstance(value, str),
                'Extra stack parameters must map non-empty string keys to string values')
        require(not key.startswith('Oidc') and key != 'IdentityProvider',
                'Oidc and IdentityProvider parameters must be configured via identity_provider')
        require(not any(char in value for char in ('\r', '\n', '\x00')),
                f'Stack parameter {key} contains unsupported control characters')
        if value == '':
            params.pop(key, None)
        else:
            params[key] = value


def stack_parameters(config: Any, image: str) -> list[dict[str, str]]:
    params: dict[str, str] = {
        'Protection': REQUIRED_PROTECTION, 'NamePrefix': REQUIRED_GATE_PREFIX,
        'ServerImageUri': image, 'AdminEmail': config.admin_email,
    }
    if config.console_bundle_version:
        params['ConsoleBundleVersion'] = config.console_bundle_version
    params.update(_oidc_stack_parameters(config))
    if extra := getattr(config, 'extra_parameters', None):
        _merge_extra_parameters(params, extra)
    return [{'ParameterKey': key, 'ParameterValue': value} for key, value in params.items()]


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
    text = aws_error_text(service, stderr)
    raise AwsCommandError(f'aws {service} {operation} failed{detail}{": " + text if text else ""}', error_code=code,
                          refusal=refusal_in(stderr, f'{service} {operation}'))


class AwsJsonTransport:
    """Shared region-bound AWS CLI JSON transport whose errors carry only redacted text."""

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
        turn_off_termination_protection(self, _describe_stack(self, stack_id), self._config.cfn_role_arn)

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
                '--parameters', json.dumps(stack_parameters(self._config, image)),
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


def _stack_parameter_values(stack: dict) -> dict:
    return {p.get('ParameterKey'): p.get('ParameterValue') for p in (stack.get('Parameters') or [])}


def _has_no_protection_input(stack: dict) -> bool:
    """A stack that wraps a disposable install, or holds its experiments, takes no deletion protection parameter."""
    return any(tag.get('Key') == 'honua:stack-role' and tag.get('Value') in DISPOSABLE_STACK_ROLES
               for tag in stack.get('Tags') or [])


def _is_unprotected(stack: dict) -> bool:
    params = _stack_parameter_values(stack)
    return all(params.get(key) == value for key, value in unprotect_overrides(params).items())


def _unprotect_parameters(stack: dict) -> list[str]:
    overrides = unprotect_overrides(_stack_parameter_values(stack))
    seen: set[str] = set()
    args: list[str] = []
    for param in (stack.get('Parameters') or []):
        key = str(param.get('ParameterKey', ''))
        if not key or key in seen:
            continue
        seen.add(key)
        entry = (
            f'ParameterKey={key},ParameterValue={overrides[key]}'
            if key in overrides
            else f'ParameterKey={key},UsePreviousValue=true'
        )
        args.append(entry)
    for key, value in overrides.items():
        if key not in seen:
            args.append(f'ParameterKey={key},ParameterValue={value}')
    return args


def update_tags(stack: dict) -> list[str]:
    """The stack's own tags with the gate's; the gate role may update a stack only with the gate tag in the request."""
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
    if _has_no_protection_input(stack):
        return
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
    require_disposable_gate_stack(stack)
    try:
        aws(
            'cloudformation', 'update-stack',
            '--stack-name', stack_id,
            '--use-previous-template',
            '--capabilities', *STACK_CAPABILITIES,
            '--tags', *update_tags(stack),
            '--parameters', *_unprotect_parameters(stack),
        )
    except NoStackUpdatesNeeded:
        return
    _wait_for_unprotect_update(aws, stack_id, wait_fn)
