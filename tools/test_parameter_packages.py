"""Fail-closed unit tests for the parameter-packages release gate producer."""
from __future__ import annotations

import copy
from email.message import Message
import json
import pytest
import yaml

from candidate_lock_file import canonical_bytes, sha256
from launch_stack_aws import DEFAULT_IDENTITY_PROVIDER, EXTERNAL_IDENTITY_PROVIDER, stack_parameters
from launch_stack_https import HttpsObservationError, observe_readiness_https
from leftover_account_fake import LeftoverAccount
from native_ecs_lifecycle import ReadinessWait
import parameter_package_results as results
import parameter_packages as pp
import run_launch_stack_qualification as qual
from test_cfn_template import hardened_template
from test_launch_stack_observations import responses as base_runtime_responses
from test_run_launch_stack_qualification import (
    AMD64_DIGEST, ARM64_DIGEST, CFN_ROLE_ARN, FRONTEND_ORIGIN, IMAGE_REF, IMAGE_REPO,
    INDEX_DIGEST, LOCK_DIGEST, SHA,
)

ACCOUNT = '000000000000'
RUN_URL = 'https://github.com/honua-io/honua-release/actions/runs/42'
OIDC_AUTHORITY = 'https://idp.example.test/pool'
OIDC_CLIENT_ID = 'client-12345'
OIDC_SECRET_ARN = f'arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:honua-gate-idp-AbCdEf'
CLOUDFRONT_DOMAIN = 'd111111abcdef8.cloudfront.net'

EXTRA_PARAMETERS = {
    'NamePrefix': {'Type': 'String', 'Default': 'honua'},
    'AdminEmail': {'Type': 'String', 'Default': ''},
    'OpsNotificationEmail': {'Type': 'String', 'Default': ''},
    'OidcAuthority': {'Type': 'String', 'Default': ''},
    'OidcClientId': {'Type': 'String', 'Default': ''},
    'OidcClientSecretArn': {'Type': 'String', 'Default': ''},
    'OidcRoleClaimType': {'Type': 'String', 'Default': ''},
    'ConsoleBundleVersion': {'Type': 'String', 'Default': ''},
    'DomainNames': {'Type': 'String', 'Default': ''},
    'HostedZoneId': {'Type': 'String', 'Default': ''},
    'OptionalFeatures': {'Type': 'String', 'Default': ''},
    'EnableVaultLock': {'Type': 'String', 'Default': 'false', 'AllowedValues': ['true', 'false']},
    'Size': {'Type': 'String', 'Default': 'Small', 'AllowedValues': ['Small', 'Medium', 'Large']},
    'MinTasks': {'Type': 'Number', 'Default': -1, 'MinValue': -1, 'MaxValue': 10},
    'DeletionProtection': {'Type': 'String', 'Default': 'true', 'AllowedValues': ['true', 'false']},
    'CpuArchitecture': {'Type': 'String', 'Default': 'ARM64', 'AllowedValues': ['ARM64', 'X86_64']},
}

EXTRA_CONDITIONS = {
    'ConsolePublished': {'Fn::Not': [{'Fn::Equals': [{'Fn::FindInMap': ['Published', 'Console', 'Url']}, '']}]},
    'ProtectionWatch': {'Fn::Equals': [{'Ref': 'Protection'}, 'Watch']},
    'ProtectionEnforcing': {'Fn::Not': [{'Condition': 'ProtectionWatch'}]},
    'CognitoIdentity': {'Fn::Equals': [{'Ref': 'OidcAuthority'}, '']},
    'ServerImageOverride': {'Fn::Not': [{'Fn::Equals': [{'Ref': 'ServerImageUri'}, '']}]},
    'ConsoleOff': {'Fn::Equals': [{'Ref': 'ConsoleBundleVersion'}, 'off']},
    'Console': {'Fn::And': [{'Fn::Not': [{'Condition': 'ConsoleOff'}]}, {'Condition': 'ConsolePublished'}]},
    'ConsoleDeploy': {'Fn::And': [{'Condition': 'Console'},
                                  {'Fn::Equals': [{'Ref': 'ConsoleBundleVersion'}, '']}]},
    'BurstableDatabase': {'Fn::Not': [{'Fn::Equals': [{'Ref': 'Size'}, 'Large']}]},
    'MaintenanceTasks': {'Fn::Equals': [{'Ref': 'MinTasks'}, '0']},
    'DeletionProtected': {'Fn::Equals': [{'Ref': 'DeletionProtection'}, 'true']},
    'OpsEast': {'Fn::Equals': [{'Ref': 'AWS::Region'}, 'us-east-1']},
    'VaultLocked': {'Fn::Equals': [{'Ref': 'EnableVaultLock'}, 'true']},
}

EXTRA_RULES = {
    'CognitoAdmin': {
        'RuleCondition': {'Fn::Equals': [{'Ref': 'OidcAuthority'}, '']},
        'Assertions': [{'Assert': {'Fn::Not': [{'Fn::Equals': [{'Ref': 'AdminEmail'}, '']}]},
                        'AssertDescription': 'AdminEmail is required with Cognito.'}],
    },
    'OidcRequired': {
        'RuleCondition': {'Fn::Not': [{'Fn::Equals': [{'Ref': 'OidcAuthority'}, '']}]},
        'Assertions': [{'Assert': {'Fn::Not': [{'Fn::Equals': [{'Ref': 'OidcClientId'}, '']}]},
                        'AssertDescription': 'OidcClientId is required with OidcAuthority.'}],
    },
}


def make_template_dict() -> dict:
    tpl = hardened_template()
    tpl['Mappings'] = {'Published': {'Server': {'Image': IMAGE_REF},
                                     'Console': {'Url': 'https://releases.honua.io/c/console.zip'}}}
    tpl['Parameters'].update(copy.deepcopy(EXTRA_PARAMETERS))
    tpl['Parameters'].pop('DatabaseDeletionProtection', None)
    tpl['Conditions'] = copy.deepcopy(EXTRA_CONDITIONS)
    tpl['Rules'] = copy.deepcopy(EXTRA_RULES)
    container = tpl['Resources']['ServerTask']['Properties']['ContainerDefinitions'][0]
    container['Image'] = {'Fn::If': ['ServerImageOverride', {'Ref': 'ServerImageUri'},
                                     {'Fn::FindInMap': ['Published', 'Server', 'Image']}]}
    return tpl


def make_lock_and_template(template_dict: dict | None = None) -> tuple[bytes, bytes]:
    tpl = make_template_dict() if template_dict is None else template_dict
    template_bytes = yaml.safe_dump(tpl, sort_keys=False).encode('utf-8')
    lock = {
        'platformRelease': '2026.1-rc.4', 'platformLockSha256': LOCK_DIGEST,
        'previousRelease': {'tag': '2026.1-rc.3'},
        'installer': {'qualificationPackage': {
            'url': 'https://releases.honua.io/candidates/test/',
            'manifestSha256': 'sha256:' + '1' * 64, 'templateSha256': sha256(template_bytes),
        }},
        'components': {'honua-server': {
            'sourceRevision': SHA,
            'artifacts': [{'kind': 'image', 'coordinate': f'{IMAGE_REPO}:nightly-aot-aaaaaaa',
                           'digest': INDEX_DIGEST, 'platformDigests': {'amd64': AMD64_DIGEST, 'arm64': ARM64_DIGEST}}],
        }},
    }
    return canonical_bytes(lock), template_bytes


def make_mini_packages() -> tuple[pp.ParameterPackage, ...]:
    return (
        pp.ParameterPackage(name='default-cognito', region='us-east-1', sign_in=DEFAULT_IDENTITY_PROVIDER,
                            use_template_image=True),
        pp.ParameterPackage(
            name='watch-large-west', region='us-west-2', sign_in=EXTERNAL_IDENTITY_PROVIDER,
            oidc_env_prefix='HONUA_GATE_PP_EXTERNAL_', oidc_role_claim_type='groups',
            parameters={'Protection': 'Watch', 'DeletionProtection': 'false', 'ConsoleBundleVersion': 'off',
                        'Size': 'Large', 'MinTasks': '0', 'OptionalFeatures': 'batch,public-data',
                        'EnableVaultLock': 'true', 'OpsNotificationEmail': 'ops@honua.io'},
        ),
    )


def make_env(**overrides: str) -> dict[str, str]:
    base = {
        'HONUA_GATE_ADMIN_EMAIL': 'launch-stack-gate@honua.io',
        'HONUA_GATE_OIDC_AUTHORITY': OIDC_AUTHORITY, 'HONUA_GATE_OIDC_CLIENT_ID': OIDC_CLIENT_ID,
        'HONUA_GATE_OIDC_CLIENT_SECRET_ARN': OIDC_SECRET_ARN,
        'HONUA_GATE_PP_EXTERNAL_OIDC_AUTHORITY': OIDC_AUTHORITY, 'HONUA_GATE_PP_EXTERNAL_OIDC_CLIENT_ID': OIDC_CLIENT_ID,
        'HONUA_GATE_PP_EXTERNAL_OIDC_CLIENT_SECRET_ARN': OIDC_SECRET_ARN.replace('us-east-1', 'us-west-2'),
    }
    return base | overrides


def _build_outputs(parsed: dict[str, str]) -> list[dict[str, str]]:
    first_domain = parsed.get('DomainNames', '').split(',', 1)[0]
    origin = f'https://{first_domain}' if first_domain else FRONTEND_ORIGIN
    outputs = [
        {'OutputKey': 'HonuaUrl', 'OutputValue': origin},
        {'OutputKey': 'CloudFrontDomain', 'OutputValue': CLOUDFRONT_DOMAIN},
        {'OutputKey': 'SignInIssuerUrl', 'OutputValue': 'https://signin.example.test'},
        {'OutputKey': 'SignInClientId', 'OutputValue': 'client-pub'},
    ]
    if not parsed.get('OidcAuthority'):
        outputs.extend([
            {'OutputKey': 'CognitoUserPoolId', 'OutputValue': 'us-east-1_Pool123'},
            {'OutputKey': 'CognitoHostedUiUrl', 'OutputValue': 'https://honua.auth.us-east-1.amazoncognito.com'},
        ])
    if parsed.get('ConsoleBundleVersion') != 'off':
        outputs.append({'OutputKey': 'ConsoleUrl', 'OutputValue': f'{origin}/console/'})
    return outputs


class FakePackageAws:
    """In-memory regional AWS fake decoding JSON stack parameters and recording teardown."""

    def __init__(self, config: pp.PackageStackConfig, template_bytes: bytes, state: dict) -> None:
        self.config = config
        self.template_bytes = template_bytes
        self.log = state['log']
        self.mutate_outputs = state.get('mutate_outputs')
        self.account = LeftoverAccount()
        self.stacks: dict[str, dict] = {}
        self.deleted: list[str] = []

    def scope(self) -> tuple[str, str]:
        return ACCOUNT, self.config.region

    def prepare_delete(self, stack_id: str) -> None:
        stack = self.stacks[stack_id]
        params = {p['ParameterKey']: p['ParameterValue'] for p in stack['Parameters']}
        params['DeletionProtection'] = 'false'
        stack['Parameters'] = [{'ParameterKey': k, 'ParameterValue': v} for k, v in params.items()]

    def create_stack(self, owned, image: str) -> str:
        encoded = json.dumps(stack_parameters(self.config, image))
        parsed = {entry['ParameterKey']: entry['ParameterValue'] for entry in json.loads(encoded)}
        stack_id = (f'arn:aws:cloudformation:{self.config.region}:{ACCOUNT}:stack/'
                    f'{owned.stack_name}/00000000-0000-0000-0000-000000000001')
        outputs = _build_outputs(parsed)
        if self.mutate_outputs:
            self.mutate_outputs(owned.stack_name, outputs, parsed)
        self.stacks[stack_id] = {
            'StackId': stack_id, 'StackName': owned.stack_name, 'StackStatus': 'CREATE_COMPLETE',
            'LastUpdatedTime': '2026-12-28T10:00:00Z',
            'Parameters': [{'ParameterKey': k, 'ParameterValue': v} for k, v in parsed.items()],
            'Outputs': outputs, 'Tags': [{'Key': 'HonuaGate', 'Value': 'true'}, *owned.tags],
        }
        self.log.append({'stack_name': owned.stack_name, 'region': self.config.region, 'params': parsed})
        return stack_id

    def _find_stack(self, ident: str) -> dict:
        return self.stacks[ident] if ident in self.stacks else next(s for s in self.stacks.values() if s['StackName'] == ident)

    def _cloudformation(self, operation: str, args: tuple[str, ...]) -> dict:
        if operation == 'wait':
            return {}
        if operation == 'get-template':
            return {'TemplateBody': self.template_bytes.decode('utf-8')}
        if operation == 'list-stacks':
            return {'StackSummaries': [{'StackName': s['StackName'], 'StackId': s['StackId']} for s in self.stacks.values()]}
        stack = self._find_stack(args[args.index('--stack-name') + 1])
        if operation == 'describe-stacks':
            return {'Stacks': [copy.deepcopy(stack)]}
        if operation == 'delete-stack':
            stack['StackStatus'] = 'DELETE_COMPLETE'
            self.deleted.append(stack['StackName'])
            return {}
        resources = [{**item, 'ResourceStatus': 'DELETE_COMPLETE' if stack['StackStatus'] == 'DELETE_COMPLETE'
                      else 'CREATE_COMPLETE'} for item in base_runtime_responses()['list-stack-resources']['StackResourceSummaries']]
        return {'StackResourceSummaries': resources}

    def _runtime_read(self, operation: str, args: tuple[str, ...]) -> dict:
        data = base_runtime_responses()
        if operation == 'describe-tasks':
            arch = self.config.extra_parameters.get('CpuArchitecture', 'ARM64')
            data['describe-tasks']['tasks'][0]['containers'][0]['imageDigest'] = ARM64_DIGEST if arch == 'ARM64' else AMD64_DIGEST
            return data['describe-tasks']
        if operation == 'get-metric-statistics':
            return data['get-metric-statistics'][args[args.index('--metric-name') + 1]]
        return data[operation]

    def __call__(self, service: str, operation: str, *args: str) -> dict:
        if self.account.answers(service, operation):
            return self.account(service, operation, *args)
        return self._cloudformation(operation, args) if service == 'cloudformation' else self._runtime_read(operation, args)


def make_fake_deps(
    template_bytes: bytes, mutate_outputs=None, probe_https=None, probe_readiness=None,
) -> tuple[pp.PackageDeps, list[dict]]:
    state = {'log': [], 'mutate_outputs': mutate_outputs}
    ok_probe = lambda _origin, _host: {'responses': []}
    deps = pp.PackageDeps(
        adapter_factory=lambda cfg: FakePackageAws(cfg, template_bytes, state),
        probe_https=probe_https or ok_probe,
        probe_readiness=probe_readiness or probe_https or ok_probe,
        readiness_wait=ReadinessWait(attempts=1, poll_seconds=0, sleep=lambda _s: None),
        https_wait=ReadinessWait(attempts=3, poll_seconds=0, sleep=lambda _s: None),
    )
    return deps, state['log']


def make_run_spec(tmp_path, bundle: tuple[bytes, bytes], env: dict[str, str] | None = None) -> pp.RunSpec:
    lock_bytes, template_bytes = bundle
    return pp.RunSpec(
        lock_bytes=lock_bytes, template_bytes=template_bytes,
        template_url='https://templates.example.test/deploy.yaml', cfn_role_arn=CFN_ROLE_ARN,
        run_id='42', run_attempt='1', run_url=RUN_URL, journal_dir=tmp_path / 'journals',
        environ=make_env() if env is None else env,
    )


def test_default_cognito_omits_oidc_preserves_commas_and_warns_on_vault_lock(tmp_path, capsys):
    bundle = make_lock_and_template()
    deps, created = make_fake_deps(bundle[1])
    result = pp.run_parameter_packages(make_run_spec(tmp_path, bundle), deps, make_mini_packages())
    assert result['schema'] == pp.CASE_RESULTS_SCHEMA and result['producer'] == pp.PRODUCER
    assert result['candidateLockSha256'] == sha256(bundle[0]) and result['cases'][0]['status'] == pp.PASSED
    default_call = next(item for item in created if item['stack_name'].endswith('-default-cognito'))
    assert 'OidcAuthority' not in default_call['params'] and 'ServerImageUri' not in default_call['params']
    assert default_call['params']['AdminEmail'] == 'launch-stack-gate@honua.io'
    west_call = next(item for item in created if item['stack_name'].endswith('-watch-large-west'))
    assert west_call['params']['OptionalFeatures'] == 'batch,public-data'
    stderr = capsys.readouterr().err
    assert 'delete-backup-vault-lock-configuration' in stderr and '7 days' in stderr and ACCOUNT not in stderr


def test_https_probe_retries_routes_custom_domain_and_skips_zero_task_maintenance(tmp_path):
    bundle = make_lock_and_template()
    probes: list[tuple[str, str, str | None]] = []

    def flaky(kind: str):
        def _probe(origin: str, connect_host: str | None) -> dict:
            probes.append((kind, origin, connect_host))
            if len(probes) < 3:
                raise HttpsObservationError('not ready yet')
            return {'responses': []}
        return _probe

    no_dns_pkg = pp.ParameterPackage(
        name='custom-no-dns', region='us-west-2', sign_in=EXTERNAL_IDENTITY_PROVIDER,
        oidc_env_prefix='HONUA_GATE_PP_EXTERNAL_',
        parameters={'Protection': 'Contain', 'DomainNames': 'west.example.test', 'ConsoleBundleVersion': '2026.1-rc.4'},
    )
    with_dns_pkg = pp.ParameterPackage(
        name='custom-with-dns', region='us-east-1', sign_in=DEFAULT_IDENTITY_PROVIDER,
        parameters={'Protection': 'Contain', 'DomainNames': 'a.example.test,b.example.test', 'HostedZoneId': 'Z12345'},
    )
    maint_pkg = pp.ParameterPackage(
        name='restore-maint', region='us-east-1', sign_in=EXTERNAL_IDENTITY_PROVIDER,
        parameters={'Protection': 'Contain', 'MinTasks': '0'},
    )
    deps, _ = make_fake_deps(bundle[1])
    active = pp.PackageDeps(
        adapter_factory=deps.adapter_factory, probe_https=flaky('console'), probe_readiness=flaky('readiness'),
        readiness_wait=deps.readiness_wait, https_wait=deps.https_wait,
        packages=(no_dns_pkg, with_dns_pkg, maint_pkg),
    )
    assert pp.run_one_package('custom-no-dns', make_run_spec(tmp_path / 'n', bundle), active)['status'] == pp.PASSED
    assert probes == [('readiness', 'https://west.example.test', CLOUDFRONT_DOMAIN)] * 3

    probes.clear()
    assert pp.run_one_package('custom-with-dns', make_run_spec(tmp_path / 'd', bundle), active)['status'] == pp.PASSED
    assert probes == [('console', 'https://a.example.test', None)] * 3

    probes.clear()
    assert pp.run_one_package('restore-maint', make_run_spec(tmp_path / 'm', bundle), active)['status'] == pp.PASSED
    assert probes == []

    always_fail = pp.PackageDeps(
        adapter_factory=deps.adapter_factory,
        probe_https=lambda _o, _h: (_ for _ in ()).throw(OSError('name resolution failed')),
        readiness_wait=deps.readiness_wait, https_wait=ReadinessWait(2, 0, lambda _s: None),
        packages=(with_dns_pkg,),
    )
    res_fail = pp.run_one_package('custom-with-dns', make_run_spec(tmp_path / 'f', bundle), always_fail)
    assert res_fail['status'] == pp.FAILED and 'hardened HSTS' in res_fail['detail']


def test_direct_origin_https_transport_and_readiness_probe(monkeypatch):
    recorded: dict[str, object] = {}

    class FakeContext:
        def wrap_socket(self, sock, *, server_hostname=None):
            recorded['sni'] = server_hostname
            return sock

    class FakeResponse:
        status = 200
        will_close = False
        headers = Message()
        headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains; preload'

        def read(self, _amt=None):
            return b''

    def fake_http_connect(conn):
        recorded['tcp_host'] = conn.host
        conn.sock = object()

    def fake_request(conn, method, path, headers=None):
        conn.connect()
        recorded['request'] = (method, path, headers)

    monkeypatch.setattr(qual.ssl, 'create_default_context', lambda: FakeContext())
    monkeypatch.setattr(qual.http.client.HTTPConnection, 'connect', fake_http_connect)
    monkeypatch.setattr(qual.http.client.HTTPSConnection, 'request', fake_request)
    monkeypatch.setattr(qual.http.client.HTTPSConnection, 'getresponse', lambda _c: FakeResponse())
    monkeypatch.setattr(qual.http.client.HTTPSConnection, 'close', lambda _c: None)

    with qual._StrictHttpsTransport(connect_host=CLOUDFRONT_DOMAIN) as transport:
        result = observe_readiness_https(transport, 'https://west.example.test')
    assert result['responses'] == [{'path': '/healthz/ready', 'status': 200, 'hstsMaxAge': 31536000}]
    assert recorded == {
        'tcp_host': CLOUDFRONT_DOMAIN, 'sni': 'west.example.test',
        'request': ('GET', '/healthz/ready', {'Accept-Encoding': 'identity', 'Host': 'west.example.test'}),
    }


def test_cleanup_subcommand_deletes_started_stack_without_fetching_package(tmp_path, monkeypatch):
    bundle = make_lock_and_template()
    state = {'log': []}
    holder: dict[str, FakePackageAws] = {}

    def factory(cfg: pp.PackageStackConfig) -> FakePackageAws:
        return holder.setdefault(cfg.region, FakePackageAws(cfg, bundle[1], state))

    spec = make_run_spec(tmp_path, bundle)
    resolved = pp.resolve_packages(make_mini_packages()[:1], make_env(), '42-1')[0]
    aws = factory(pp.PackageStackConfig(
        region=resolved.spec.region, template_url=spec.template_url, cfn_role_arn=CFN_ROLE_ARN,
        admin_email=resolved.admin_email, identity_provider=resolved.identity_provider, extra_parameters=resolved.parameters,
    ))
    attempt = pp.StackAttempt(spec.journal_dir / 'default-cognito.json', resolved.stack_name,
                              ACCOUNT, 'us-east-1', 'run-42-attempt-1')
    with pp.open_attempt(attempt, IMAGE_REF) as owned:
        owned.begin_create()
        owned.observe(aws, stack_id=aws.create_stack(owned, IMAGE_REF))

    monkeypatch.setenv('HONUA_GATE_CFN_ROLE_ARN', CFN_ROLE_ARN)
    rc = pp.main(
        ['cleanup', '--journal-dir', str(spec.journal_dir)],
        fetch=lambda _url: pytest.fail('cleanup must not fetch the installer package'),
        deps=pp.PackageDeps(adapter_factory=factory),
    )
    assert rc == 0 and aws.deleted == [resolved.stack_name]


@pytest.mark.parametrize(('dates', 'observed'), [
    (('2026-12-10T10:00:00Z', '2026-12-09T10:00:00Z'), '2026-12-09T10:00:00Z'), (('2026-12-10T10:00:00Z', None), None)])
def test_the_case_is_dated_by_the_package_that_was_tested_first(dates, observed):
    catalog = make_mini_packages()[:2]
    docs = {package.name: {'observedAt': date} for package, date in zip(catalog, dates, strict=True)}
    assert results._first_observed(results.MergeInput('success', 'success', {}, docs, catalog)) == observed
