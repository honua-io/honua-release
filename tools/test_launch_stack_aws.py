"""Unit tests for the Launch Stack AWS CLI adapter and producer workflow contract."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

from launch_stack_aws import (
    UNPROTECT_POLL_SECONDS, AwsCliAdapter, AwsCommandError, AwsJsonTransport, IdentityProviderConfig,
    disable_deletion_protection, resolve_identity_provider, stack_parameters,
)
from launch_stack_observations import ObservationError
import run_launch_stack_qualification as driver
from test_run_launch_stack_qualification import (
    CFN_ROLE_ARN, IMAGE_REF, INDEX_DIGEST, LOCK_DIGEST, SHA, STACK, STACK_ID, TEMPLATE_URL, _config,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / '.github/workflows/produce-launch-stack-proof.yml'
OIDC_AUTHORITY = 'https://idp.example.test/pool'
OIDC_CLIENT_ID = 'client-12345'
OIDC_SECRET_ARN = 'arn:aws:secretsmanager:us-east-1:000000000000:secret:honua-gate-idp-AbCdEf'
OIDC_ENV_VARS = (
    'HONUA_GATE_IDENTITY_PROVIDER',
    'HONUA_GATE_OIDC_AUTHORITY',
    'HONUA_GATE_OIDC_CLIENT_ID',
    'HONUA_GATE_OIDC_CLIENT_SECRET_ARN',
)


def _external_idp(**overrides) -> IdentityProviderConfig:
    base = {
        'provider': '',
        'oidc_authority': OIDC_AUTHORITY,
        'oidc_client_id': OIDC_CLIENT_ID,
        'oidc_client_secret_arn': OIDC_SECRET_ARN,
    }
    base.update(overrides)
    return IdentityProviderConfig(**base)


def _preflight_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    base = {
        'PATH': os.environ['PATH'],
        'GITHUB_OUTPUT': str(tmp_path / 'gh_output'),
        'GITHUB_RUN_ID': '42',
        'GITHUB_RUN_ATTEMPT': '1',
        'HONUA_GATE_RELEASE_ROLE_ARN': CFN_ROLE_ARN,
        'HONUA_GATE_LANE_ROLE_ARN': CFN_ROLE_ARN,
        'HONUA_GATE_CFN_ROLE_ARN': CFN_ROLE_ARN,
        'TEMPLATE_URL_OVERRIDE': '',
        'HARNESS_COMMIT': '',
        'HONUA_GATE_IDENTITY_PROVIDER': '',
        'HONUA_GATE_OIDC_AUTHORITY': '',
        'HONUA_GATE_OIDC_CLIENT_ID': '',
        'HONUA_GATE_OIDC_CLIENT_SECRET_ARN': '',
        'SERVER_SHA': SHA,
        'SERVER_DIGEST': INDEX_DIGEST,
        'LOCK_DIGEST': LOCK_DIGEST,
        'STACK_SUFFIX': '',
        'CONSOLE_BUNDLE_VERSION': '',
        'KEEP_STACK': 'false',
    }
    base.update(overrides)
    return base


def test_aws_cli_adapter_passes_hardened_params_and_redacts_stderr(tmp_path):
    captured = []

    def fake_runner(argv, **_kwargs):
        captured.append(argv)
        if 'create-stack' in argv and '--stack-name' in argv:
            return subprocess.CompletedProcess(argv, 0, f'{{"StackId": "{STACK_ID}"}}', '')
        return subprocess.CompletedProcess(
            argv, 254, '',
            'An error occurred (AccessDenied) when calling DescribeStacks: arn:aws:iam::999999999999:role/secret',
        )

    cfg = _config(tmp_path, console_bundle_version='2026.1-rc.2')
    adapter = AwsCliAdapter(cfg, runner=fake_runner)
    attempt = driver.StackAttempt(cfg.journal_path, STACK, '000000000000', 'us-east-1', cfg.attempt_id)
    with driver.open_attempt(attempt, IMAGE_REF) as owned:
        assert adapter.create_stack(owned, IMAGE_REF) == STACK_ID
    cmd = captured[0]
    assert 'Key=HonuaGate,Value=true' in cmd
    raw_params = cmd[cmd.index('--parameters') + 1]
    params = {item['ParameterKey']: item['ParameterValue'] for item in json.loads(raw_params)}
    assert params['Protection'] == 'Contain'
    assert 'WatchdogMode' not in params, 'the stack must run the watchdog a customer gets by default'
    assert params['NamePrefix'] == 'honua-gate'
    assert 'BucketNamePrefix' not in params
    assert params['ServerImageUri'] == IMAGE_REF
    assert params['ConsoleBundleVersion'] == '2026.1-rc.2'
    assert 'IdentityProvider' not in params and 'OidcAuthority' not in params

    with pytest.raises(AwsCommandError) as exc_info:
        adapter('cloudformation', 'describe-stacks', '--stack-name', STACK)
    assert 'AccessDenied' in str(exc_info.value) and '999999999999' not in str(exc_info.value)


def _aws_failure(service, stderr):
    transport = AwsJsonTransport(
        'us-east-1', runner=lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 254, '', stderr))
    with pytest.raises(AwsCommandError) as raised:
        transport(service, 'some-operation')
    return str(raised.value)


def test_an_aws_error_says_what_aws_answered_without_accounts_hosts_or_credentials():
    said = _aws_failure('fis', (
        '\nAn error occurred (AccessDeniedException) when calling the StartExperiment operation (reached max retries: 2):'
        ' User: arn:aws:sts::999999999999:assumed-role/Gate/run is not authorized to perform: fis:StartExperiment'
        '\n on db.abcdefgh1234.us-east-1.rds.amazonaws.com with token AKIAABCDEFGHIJKLMNOP for ops@example.invalid\n'))
    assert said.startswith('aws fis some-operation failed (AccessDeniedException): User: ')
    assert 'is not authorized to perform: fis:StartExperiment on ' in said
    for private in ('999999999999', 'assumed-role', 'abcdefgh1234', 'AKIAABCDEFGHIJKLMNOP', 'ops@example'):
        assert private not in said


@pytest.mark.parametrize(('text', 'private'), [
    ("Value 'S3cretPw!' at 'parameters.1.member.parameterValue' failed to satisfy constraint", 'S3cretPw'),
    ('Unable to reach https://sign-in.example.invalid/oauth2/default', 'example.invalid'),
    ('Bucket honua-state_123456789012_x does not exist', '123456789012'),
    ('Account 1234-5678-9012 is suspended', '5678'),
])
def test_an_aws_error_does_not_repeat_private_values(text, private):
    said = _aws_failure('cloudformation', f'An error occurred (ValidationError) when calling the X operation: {text}')
    assert private not in said and '<redacted>' in said


def test_a_long_aws_error_is_cut():
    said = _aws_failure('fis', f'An error occurred (X) when calling the Y operation: {"many words " * 200}')
    assert len(said) < 400 and said.endswith('...')


@pytest.mark.parametrize(('service', 'stderr', 'said'), [
    ('fis', 'An error occurred (ValidationException) when calling the X operation: ', ' (ValidationException)'),
    ('fis', "Error parsing parameter '--parameters': received: 'hunter2'", ''),
    ('cognito-idp', 'An error occurred (X) when calling the Y operation: hunter2', ' (X)'),
    ('ssm', 'An error occurred (X) when calling the Y operation: hunter2', ' (X)'),
    ('secretsmanager', "An error occurred (ValidationException) when calling the PutSecretValue operation: 'hunter2'",
     ' (ValidationException)'),
])
def test_an_aws_error_that_is_empty_or_could_quote_the_input_adds_nothing(service, stderr, said):
    assert _aws_failure(service, stderr) == f'aws {service} some-operation failed{said}'


@pytest.mark.parametrize('provider', ['', 'External'])
def test_aws_cli_adapter_passes_external_oidc_parameters(tmp_path, provider):
    captured = []

    def fake_runner(argv, **_kwargs):
        captured.append(argv)
        return subprocess.CompletedProcess(argv, 0, f'{{"StackId": "{STACK_ID}"}}', '')

    cfg = _config(tmp_path, identity_provider=_external_idp(provider=provider))
    adapter = AwsCliAdapter(cfg, runner=fake_runner)
    attempt = driver.StackAttempt(cfg.journal_path, STACK, '000000000000', 'us-east-1', cfg.attempt_id)
    with driver.open_attempt(attempt, IMAGE_REF) as owned:
        assert adapter.create_stack(owned, IMAGE_REF) == STACK_ID
    params = {item['ParameterKey']: item['ParameterValue'] for item in stack_parameters(cfg, IMAGE_REF)}
    assert 'IdentityProvider' not in params
    assert params['OidcAuthority'] == OIDC_AUTHORITY
    assert params['OidcClientId'] == OIDC_CLIENT_ID
    assert params['OidcClientSecretArn'] == OIDC_SECRET_ARN
    assert params['OidcRoleClaimType'] == 'cognito:groups'
    cmd = captured[0]
    sent = {item['ParameterKey']: item['ParameterValue'] for item in json.loads(cmd[cmd.index('--parameters') + 1])}
    assert sent['OidcAuthority'] == OIDC_AUTHORITY


@pytest.mark.parametrize('idp', [
    IdentityProviderConfig(),
    IdentityProviderConfig(provider='Cognito'),
])
def test_cognito_default_omits_oidc_parameters(tmp_path, idp):
    assert resolve_identity_provider(idp, 'us-east-1') == 'Cognito'
    params = stack_parameters(_config(tmp_path, identity_provider=idp), IMAGE_REF)
    assert all('IdentityProvider' not in item['ParameterKey'] and 'Oidc' not in item['ParameterKey'] for item in params)


def test_explicit_cognito_override_keeps_default_sign_in_when_env_sets_oidc(tmp_path):
    env = {
        'HONUA_GATE_IDENTITY_PROVIDER': 'External',
        'HONUA_GATE_OIDC_AUTHORITY': OIDC_AUTHORITY,
        'HONUA_GATE_OIDC_CLIENT_ID': OIDC_CLIENT_ID,
        'HONUA_GATE_OIDC_CLIENT_SECRET_ARN': OIDC_SECRET_ARN,
    }
    idp = driver.identity_provider_from_env(env, IdentityProviderConfig(provider='Cognito'))
    assert resolve_identity_provider(idp, 'us-east-1') == 'Cognito'
    params = stack_parameters(_config(tmp_path, identity_provider=idp), IMAGE_REF)
    assert all('Oidc' not in item['ParameterKey'] for item in params)


def test_stack_parameters_applies_extra_package_parameters_and_preserves_commas_in_json(tmp_path):
    captured: list[list[str]] = []

    class PackageConfig:
        region = 'us-west-2'
        template_url = TEMPLATE_URL
        cfn_role_arn = CFN_ROLE_ARN
        admin_email = 'gate@honua.io'
        console_bundle_version = ''
        identity_provider = IdentityProviderConfig(
            provider='External',
            oidc_authority=OIDC_AUTHORITY,
            oidc_client_id=OIDC_CLIENT_ID,
            oidc_client_secret_arn=OIDC_SECRET_ARN.replace('us-east-1', 'us-west-2'),
            oidc_role_claim_type='',
        )
        extra_parameters = {
            'Protection': 'Watch',
            'Size': 'Large',
            'CpuArchitecture': 'X86_64',
            'ServerImageUri': '',
            'AdminEmail': '',
            'OpsNotificationEmail': 'ops@honua.io',
            'OptionalFeatures': 'batch,public-data',
            'AllowedBrowserOrigins': 'https://a.example.org,https://b.example.org',
            'AdminAllowedCidrs': '203.0.113.0/24;2001:db8::/32',
        }

    cfg = PackageConfig()
    raw = stack_parameters(cfg, IMAGE_REF)
    by_key = {item['ParameterKey']: item['ParameterValue'] for item in raw}
    assert by_key['Protection'] == 'Watch' and by_key['Size'] == 'Large' and by_key['CpuArchitecture'] == 'X86_64'
    assert by_key['OpsNotificationEmail'] == 'ops@honua.io'
    assert by_key['OptionalFeatures'] == 'batch,public-data'
    assert by_key['AllowedBrowserOrigins'] == 'https://a.example.org,https://b.example.org'
    assert by_key['AdminAllowedCidrs'] == '203.0.113.0/24;2001:db8::/32'
    assert 'ServerImageUri' not in by_key and 'AdminEmail' not in by_key and 'OidcRoleClaimType' not in by_key
    assert sum(item['ParameterKey'] == 'Protection' for item in raw) == 1

    adapter = AwsCliAdapter(
        cfg, runner=lambda argv, **_kw: (captured.append(argv) or subprocess.CompletedProcess(
            argv, 0, f'{{"StackId": "{STACK_ID}"}}', '')),
    )
    attempt = driver.StackAttempt(tmp_path / 'j.json', STACK, '000000000000', 'us-west-2', 'run-42-attempt-1')
    with driver.open_attempt(attempt, IMAGE_REF) as owned:
        adapter.create_stack(owned, IMAGE_REF)
    idx = captured[0].index('--parameters')
    assert idx + 2 == len(captured[0]), '--parameters must receive one JSON array argument'
    encoded = json.loads(captured[0][idx + 1])
    assert {'ParameterKey': 'OptionalFeatures', 'ParameterValue': 'batch,public-data'} in encoded
    assert all(isinstance(entry['ParameterValue'], str) for entry in encoded)

    class SmuggledOidcConfig(PackageConfig):
        identity_provider = IdentityProviderConfig(provider='Cognito')
        extra_parameters = {'OidcAuthority': OIDC_AUTHORITY}

    with pytest.raises(ObservationError, match='Oidc'):
        stack_parameters(SmuggledOidcConfig(), IMAGE_REF)


@pytest.mark.parametrize('case', [
    (IdentityProviderConfig(provider='External'), 'External identity provider requires'),
    (IdentityProviderConfig(oidc_authority=OIDC_AUTHORITY), 'External identity provider requires'),
    (IdentityProviderConfig(oidc_client_id=OIDC_CLIENT_ID), 'External identity provider requires'),
    (IdentityProviderConfig(oidc_client_secret_arn=OIDC_SECRET_ARN), 'External identity provider requires'),
    (IdentityProviderConfig(oidc_authority=OIDC_AUTHORITY, oidc_client_id=OIDC_CLIENT_ID),
     'External identity provider requires'),
    (IdentityProviderConfig(provider='Cognito', oidc_authority=OIDC_AUTHORITY), 'IdentityProvider=Cognito'),
    (IdentityProviderConfig(provider='SAML'), 'Cognito or External'),
    (_external_idp(oidc_authority='http://idp.example.test/pool'), 'oidc_authority'),
    (_external_idp(oidc_authority='https://idp.example.test/pool,bad'), 'oidc_authority'),
    (_external_idp(oidc_client_id='client with space'), 'oidc_client_id'),
    (_external_idp(oidc_client_id='client,bad'), 'oidc_client_id'),
    (_external_idp(oidc_client_secret_arn='not-an-arn'), 'oidc_client_secret_arn'),
    (_external_idp(oidc_client_secret_arn='arn:aws:secretsmanager:us-west-2:000000000000:secret:idp-AbCdEf'),
     'region must match'),
])
def test_invalid_identity_provider_config_fails_closed_without_leaking_arn(case):
    idp, pattern = case
    with pytest.raises(ObservationError, match=pattern) as exc_info:
        resolve_identity_provider(idp, 'us-east-1')
    assert '000000000000' not in str(exc_info.value) and 'arn:aws:' not in str(exc_info.value)


def test_cli_and_env_resolve_identity_provider_config(tmp_path, monkeypatch):
    base_argv = [
        '--server-sha', SHA, '--server-digest', INDEX_DIGEST, '--platform-lock-digest', LOCK_DIGEST,
        '--stack-name', STACK, '--attempt-id', 'run-42-attempt-1',
        '--journal', str(tmp_path / 'j.json'), '--out', str(tmp_path / 'out'),
    ]
    monkeypatch.setenv('HONUA_GATE_TEMPLATE_URL', TEMPLATE_URL)
    monkeypatch.setenv('HONUA_GATE_CFN_ROLE_ARN', CFN_ROLE_ARN)
    monkeypatch.setenv('HONUA_GATE_OIDC_AUTHORITY', OIDC_AUTHORITY)
    monkeypatch.setenv('HONUA_GATE_OIDC_CLIENT_ID', OIDC_CLIENT_ID)
    monkeypatch.setenv('HONUA_GATE_OIDC_CLIENT_SECRET_ARN', OIDC_SECRET_ARN)
    monkeypatch.delenv('HONUA_GATE_IDENTITY_PROVIDER', raising=False)

    env_cfg = driver._config_from_env(driver._parse_args(base_argv))
    assert env_cfg.identity_provider == _external_idp()

    cli_cfg = driver._config_from_env(driver._parse_args([
        *base_argv, '--identity-provider', 'External',
        '--oidc-authority', 'https://cli.example.test/pool',
        '--oidc-client-id', 'cli-client',
        '--oidc-client-secret-arn', OIDC_SECRET_ARN,
    ]))
    assert cli_cfg.identity_provider == IdentityProviderConfig(
        provider='External', oidc_authority='https://cli.example.test/pool',
        oidc_client_id='cli-client', oidc_client_secret_arn=OIDC_SECRET_ARN,
    )


def _stack_doc(
    status: str = 'CREATE_COMPLETE',
    params: list[dict[str, str]] | None = None,
    tags: list[dict[str, str]] | None = None,
) -> dict:
    return {'Stacks': [{
        'StackId': STACK_ID,
        'StackName': STACK,
        'StackStatus': status,
        'Parameters': params if params is not None else [
            {'ParameterKey': 'Protection', 'ParameterValue': 'Contain'},
            {'ParameterKey': 'WatchdogMode', 'ParameterValue': 'NotifyOnly'},
            {'ParameterKey': 'ServerImageUri', 'ParameterValue': IMAGE_REF},
        ],
        'Tags': tags if tags is not None else [
            {'Key': 'HonuaGate', 'Value': 'true'},
            {'Key': 'HonuaGateAttempt', 'Value': 'run-42-attempt-1'},
            {'Key': 'HonuaGateOwner', 'Value': 'owner-token'},
            {'Key': 'aws:cloudformation:stack-name', 'Value': STACK},
        ],
    }]}


def test_prepare_delete_updates_stack_via_cfn_role_and_polls_until_complete(tmp_path, monkeypatch):
    captured: list[list[str]] = []
    sleeps: list[float] = []
    statuses = iter(['CREATE_COMPLETE', 'UPDATE_IN_PROGRESS', 'UPDATE_COMPLETE', 'UPDATE_COMPLETE'])
    monkeypatch.setattr('launch_stack_aws.time.sleep', sleeps.append)

    def fake_runner(argv, **_kwargs):
        captured.append(argv)
        if 'describe-stacks' in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(_stack_doc(next(statuses))), '')
        return subprocess.CompletedProcess(argv, 0, json.dumps({'StackId': STACK_ID}), '')

    AwsCliAdapter(_config(tmp_path), runner=fake_runner).prepare_delete(STACK_ID)

    update_calls = [cmd for cmd in captured if 'update-stack' in cmd]
    assert len(update_calls) == 1
    update_cmd = update_calls[0]
    assert '--use-previous-template' in update_cmd
    assert update_cmd[update_cmd.index('--role-arn') + 1] == CFN_ROLE_ARN
    assert {'CAPABILITY_IAM', 'CAPABILITY_NAMED_IAM', 'CAPABILITY_AUTO_EXPAND'} <= set(update_cmd)
    assert 'Key=HonuaGate,Value=true' in update_cmd
    assert 'Key=HonuaGateAttempt,Value=run-42-attempt-1' in update_cmd
    assert 'Key=HonuaGateOwner,Value=owner-token' in update_cmd
    assert all(not token.startswith('Key=aws:') for token in update_cmd)
    assert 'ParameterKey=Protection,ParameterValue=Watch' in update_cmd
    assert 'ParameterKey=DatabaseDeletionProtection,ParameterValue=false' in update_cmd
    assert 'ParameterKey=WatchdogMode,UsePreviousValue=true' in update_cmd
    assert 'ParameterKey=ServerImageUri,UsePreviousValue=true' in update_cmd
    assert sleeps == [UNPROTECT_POLL_SECONDS]
    assert all('elbv2' not in cmd and 'rds' not in cmd for cmd in captured)


def test_prepare_delete_leaves_a_protected_install_that_aws_agrees_to_delete(tmp_path, monkeypatch):
    monkeypatch.setattr('launch_stack_aws.time.sleep', lambda _seconds: None)
    live = {'status': 'CREATE_COMPLETE', 'protected': True}
    changes: list[str] = []

    def fake_runner(argv, **_kwargs):
        if 'describe-stacks' in argv:
            answer = _stack_doc(live['status'])
            answer['Stacks'][0]['EnableTerminationProtection'] = live['protected']
            return subprocess.CompletedProcess(argv, 0, json.dumps(answer), '')
        operation = argv[argv.index('cloudformation') + 1]
        changes.append(operation)
        if operation == 'update-stack':
            live['status'] = 'UPDATE_COMPLETE'
        if operation == 'update-termination-protection':
            assert '--no-enable-termination-protection' in argv and STACK_ID in argv
            live['protected'] = False
        if operation == 'delete-stack' and live['protected']:
            return subprocess.CompletedProcess(argv, 254, '', 'An error occurred (ValidationError) when calling the DeleteStack operation: protected')
        return subprocess.CompletedProcess(argv, 0, '{}', '')

    aws = AwsCliAdapter(_config(tmp_path), runner=fake_runner)
    aws.prepare_delete(STACK_ID)
    aws('cloudformation', 'delete-stack', '--stack-name', STACK_ID)
    assert changes == ['update-stack', 'update-termination-protection', 'delete-stack']


@pytest.mark.parametrize('status', ['ROLLBACK_COMPLETE', 'CREATE_FAILED', 'DELETE_IN_PROGRESS', 'DELETE_COMPLETE'])
def test_disable_deletion_protection_skips_non_updatable_stacks(status):
    calls: list[str] = []

    def stub(_service, operation, *_args):
        calls.append(operation)
        return _stack_doc(status=status)

    disable_deletion_protection(stub, STACK_ID, sleep=lambda _s: None)
    assert calls == ['describe-stacks']


@pytest.mark.parametrize('status', ['ROLLBACK_FAILED', 'DELETE_FAILED', 'UPDATE_ROLLBACK_FAILED'])
def test_disable_deletion_protection_fails_closed_on_protected_failed_stacks(status):
    with pytest.raises(ObservationError, match=status):
        disable_deletion_protection(lambda _s, _op, *_a: _stack_doc(status=status), STACK_ID, sleep=lambda _s: None)


def test_disable_deletion_protection_skips_already_unprotected_stack():
    calls: list[str] = []
    unprotected_params = [
        {'ParameterKey': 'Protection', 'ParameterValue': 'Watch'},
        {'ParameterKey': 'DatabaseDeletionProtection', 'ParameterValue': 'false'},
    ]

    def stub(_service, operation, *_args):
        calls.append(operation)
        return _stack_doc(status='UPDATE_COMPLETE', params=unprotected_params)

    disable_deletion_protection(stub, STACK_ID, sleep=lambda _s: None)
    assert calls == ['describe-stacks']


@pytest.mark.parametrize('role', ['ephemeral-test', 'fis-harness'])
def test_a_disposable_stack_has_no_protection_to_turn_off(role):
    calls: list[str] = []

    def stub(_service, operation, *_args):
        calls.append(operation)
        return {'Stacks': [{'StackStatus': 'CREATE_COMPLETE', 'Tags': [{'Key': 'honua:stack-role', 'Value': role}]}]}

    disable_deletion_protection(stub, STACK_ID, sleep=lambda _s: None)
    assert calls == ['describe-stacks']


def test_disable_deletion_protection_handles_no_updates_validation_error(tmp_path):
    captured: list[list[str]] = []

    def fake_runner(argv, **_kwargs):
        captured.append(argv)
        if 'describe-stacks' in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(_stack_doc()), '')
        return subprocess.CompletedProcess(
            argv, 254, '',
            'An error occurred (ValidationError) when calling the UpdateStack operation: '
            'No updates are to be performed.',
        )

    disable_deletion_protection(AwsCliAdapter(_config(tmp_path), runner=fake_runner), STACK_ID, sleep=lambda _s: None)
    assert sum('update-stack' in cmd for cmd in captured) == 1
    assert sum('describe-stacks' in cmd for cmd in captured) == 1


def test_disable_deletion_protection_re_raises_other_validation_errors(tmp_path):
    def fake_runner(argv, **_kwargs):
        if 'describe-stacks' in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(_stack_doc()), '')
        return subprocess.CompletedProcess(
            argv, 254, '',
            'An error occurred (ValidationError) when calling UpdateStack on 999999999999: bad param',
        )

    with pytest.raises(AwsCommandError) as exc_info:
        disable_deletion_protection(
            AwsCliAdapter(_config(tmp_path), runner=fake_runner), STACK_ID, sleep=lambda _s: None,
        )
    assert exc_info.value.error_code == 'ValidationError' and '999999999999' not in str(exc_info.value)


@pytest.mark.parametrize('failed_status', ['UPDATE_ROLLBACK_COMPLETE', 'UPDATE_FAILED'])
def test_disable_deletion_protection_fails_on_rollback_or_failed_update(failed_status):
    statuses = iter(['CREATE_COMPLETE', 'UPDATE_IN_PROGRESS', failed_status])

    def stub(_service, operation, *_args):
        if operation == 'describe-stacks':
            return _stack_doc(status=next(statuses))
        return {'StackId': STACK_ID}

    with pytest.raises(ObservationError, match=failed_status):
        disable_deletion_protection(stub, STACK_ID, sleep=lambda _s: None)


def test_disable_deletion_protection_overrides_existing_db_param_and_resumes_in_progress():
    update_args: list[tuple[str, ...]] = []
    protected = [{'ParameterKey': 'Protection', 'ParameterValue': 'Contain'},
                 {'ParameterKey': 'DatabaseDeletionProtection', 'ParameterValue': 'true'}]
    docs = iter([_stack_doc('CREATE_COMPLETE', params=protected), _stack_doc('UPDATE_COMPLETE')])

    def stub(_service, operation, *args):
        return (update_args.append(args) or {'StackId': STACK_ID}) if operation == 'update-stack' else next(docs)

    disable_deletion_protection(stub, STACK_ID, sleep=lambda _s: None)
    assert update_args[0].count('ParameterKey=DatabaseDeletionProtection,ParameterValue=false') == 1
    assert 'ParameterKey=DatabaseDeletionProtection,UsePreviousValue=true' not in update_args[0]

    unprotected = [{'ParameterKey': 'Protection', 'ParameterValue': 'Watch'},
                   {'ParameterKey': 'DatabaseDeletionProtection', 'ParameterValue': 'false'}]
    resume_docs = iter([_stack_doc('UPDATE_IN_PROGRESS'), _stack_doc('UPDATE_COMPLETE', params=unprotected)])
    resume_ops: list[str] = []
    disable_deletion_protection(
        lambda _s, op, *_a: (resume_ops.append(op) or next(resume_docs)), STACK_ID, sleep=lambda _s: None,
    )
    assert resume_ops == ['describe-stacks', 'describe-stacks']


def test_disable_deletion_protection_sends_deletion_protection_alone_when_the_template_has_it():
    update_args: list[tuple[str, ...]] = []
    protected = [{'ParameterKey': 'Protection', 'ParameterValue': 'Contain'},
                 {'ParameterKey': 'DeletionProtection', 'ParameterValue': 'true'},
                 {'ParameterKey': 'WatchdogMode', 'ParameterValue': 'NotifyOnly'}]
    docs = iter([_stack_doc('CREATE_COMPLETE', params=protected), _stack_doc('UPDATE_COMPLETE')])

    def stub(_service, operation, *args):
        return (update_args.append(args) or {'StackId': STACK_ID}) if operation == 'update-stack' else next(docs)

    disable_deletion_protection(stub, STACK_ID, sleep=lambda _s: None)
    parameters = [token for token in update_args[0] if token.startswith('ParameterKey=')]
    assert parameters == ['ParameterKey=Protection,UsePreviousValue=true',
                          'ParameterKey=DeletionProtection,ParameterValue=false',
                          'ParameterKey=WatchdogMode,UsePreviousValue=true']

    unprotected = [{'ParameterKey': 'Protection', 'ParameterValue': 'Contain'},
                   {'ParameterKey': 'DeletionProtection', 'ParameterValue': 'false'}]
    calls: list[str] = []
    disable_deletion_protection(
        lambda _s, op, *_a: (calls.append(op) or _stack_doc('UPDATE_COMPLETE', params=unprotected)),
        STACK_ID, sleep=lambda _s: None,
    )
    assert calls == ['describe-stacks']


def test_workflow_contract_and_preflight_fail_closed_on_missing_gate_vars(tmp_path):
    document = yaml.safe_load(WORKFLOW_PATH.read_text(encoding='utf-8'))
    triggers = document.get('on', document.get(True))
    assert set(triggers) == {'workflow_dispatch', 'workflow_call'}
    assert triggers['workflow_call']['inputs']['keep_stack']['default'] is False
    assert {'server_sha', 'server_digest', 'platform_lock_digest',
            'stack_suffix', 'template_url', 'console_bundle_version'} <= set(triggers['workflow_dispatch']['inputs'])
    assert document['permissions'] == {'contents': 'read', 'id-token': 'write'}

    job = document['jobs']['produce']
    assert job['if'] == "github.repository == 'honua-io/honua-release' && github.ref == 'refs/heads/trunk'"
    assert job['environment'] == 'gate' and job['timeout-minutes'] == 75
    preflight = next(s for s in job['steps'] if s.get('id') == 'preflight')
    env = _preflight_env(
        tmp_path,
        HONUA_GATE_RELEASE_ROLE_ARN='', HONUA_GATE_LANE_ROLE_ARN='',
        HONUA_GATE_CFN_ROLE_ARN='',
    )
    res = subprocess.run(['bash', '-c', preflight['run']], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 1
    assert 'HONUA_GATE_RELEASE_ROLE_ARN' in res.stdout
    cleanup_step = next(s for s in job['steps'] if '--cleanup-only' in str(s.get('run', '')))
    assert 'always()' in str(cleanup_step.get('if', ''))
    upload = next(s for s in job['steps'] if str(s.get('uses', '')).startswith('actions/upload-artifact@')
                  and s['with']['name'] == 'launch-stack-proof')
    assert upload['with']['if-no-files-found'] == 'error' and '!inputs.keep_stack' in upload['if']

    qualify_step = next(s for s in job['steps'] if s.get('id') == 'qualify')
    for step in (preflight, qualify_step, cleanup_step):
        for var in OIDC_ENV_VARS:
            assert step['env'].get(var) == f'${{{{ vars.{var} }}}}'
    assert 'harness_commit' in triggers['workflow_dispatch']['inputs']
    package = next(s for s in job['steps'] if s.get('id') == 'package')
    assert package['if'] == "inputs.template_url == ''" and 'tools/installer_package.py' in package['run']
    assert not any('runs_itself_install.py publish' in str(s.get('run', '')) for s in job['steps'])
    step_ids = [s.get('id') for s in job['steps']]
    assert step_ids.index('preflight') < step_ids.index('package') < step_ids.index('qualify')
    for step in (qualify_step, cleanup_step):
        assert step['env']['HONUA_GATE_TEMPLATE_URL'] == '${{ inputs.template_url || steps.package.outputs.template_url }}'
    assert "steps.package.outcome == 'success'" in cleanup_step['if']
    kept = next(s for s in job['steps'] if s.get('id') == 'kept')
    assert '--package "$RUNNER_TEMP/package"' in kept['run'] and '--console-bundle' not in kept['run']
    env['TEMPLATE_URL_OVERRIDE'] = 'http://insecure.example/deploy.yaml'
    env.update(HONUA_GATE_RELEASE_ROLE_ARN='r', HONUA_GATE_LANE_ROLE_ARN='l', HONUA_GATE_CFN_ROLE_ARN='c')
    res = subprocess.run(['bash', '-c', preflight['run']], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 1 and 'template_url must use https://' in res.stdout
    env.update(KEEP_STACK='true', TEMPLATE_URL_OVERRIDE='https://example.test/deploy.yaml')
    res = subprocess.run(['bash', '-c', preflight['run']], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 1 and 'kept stack installs the candidate installer package' in res.stdout


@pytest.mark.parametrize('case', [
    ({}, 0, ''),
    ({
        'HONUA_GATE_OIDC_AUTHORITY': OIDC_AUTHORITY,
        'HONUA_GATE_OIDC_CLIENT_ID': OIDC_CLIENT_ID,
        'HONUA_GATE_OIDC_CLIENT_SECRET_ARN': OIDC_SECRET_ARN,
    }, 0, ''),
    ({'HONUA_GATE_OIDC_AUTHORITY': OIDC_AUTHORITY}, 1, 'External identity provider requires'),
    ({'HONUA_GATE_IDENTITY_PROVIDER': 'External'}, 1, 'External identity provider requires'),
    ({'HONUA_GATE_IDENTITY_PROVIDER': 'Cognito', 'HONUA_GATE_OIDC_AUTHORITY': OIDC_AUTHORITY},
     1, 'IdentityProvider=Cognito'),
])
def test_workflow_preflight_validates_external_idp_vars(tmp_path, case):
    overrides, expected_rc, expected_msg = case
    document = yaml.safe_load(WORKFLOW_PATH.read_text(encoding='utf-8'))
    preflight = next(s for s in document['jobs']['produce']['steps'] if s.get('id') == 'preflight')
    res = subprocess.run(
        ['bash', '-c', preflight['run']],
        cwd=ROOT, env=_preflight_env(tmp_path, **overrides),
        capture_output=True, text=True, check=False,
    )
    assert res.returncode == expected_rc
    if expected_msg:
        assert '::error::' in res.stdout and expected_msg in res.stdout
