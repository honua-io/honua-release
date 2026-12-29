"""Fail-closed unit tests for the parameter-packages release gate producer."""
from __future__ import annotations

import copy
import yaml

from candidate_lock_file import canonical_bytes, sha256
from launch_stack_aws import DEFAULT_IDENTITY_PROVIDER, EXTERNAL_IDENTITY_PROVIDER, stack_parameters
from leftover_account_fake import LeftoverAccount
from native_ecs_lifecycle import ReadinessWait
import parameter_packages as pp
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

EXTRA_PARAMETERS = {
    'NamePrefix': {'Type': 'String', 'Default': 'honua'},
    'AdminEmail': {'Type': 'String', 'Default': ''},
    'OpsNotificationEmail': {'Type': 'String', 'Default': ''},
    'OidcAuthority': {'Type': 'String', 'Default': ''},
    'OidcClientId': {'Type': 'String', 'Default': ''},
    'OidcClientSecretArn': {'Type': 'String', 'Default': ''},
    'OidcRoleClaimType': {'Type': 'String', 'Default': ''},
    'ConsoleBundleVersion': {'Type': 'String', 'Default': ''},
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
    'BurstableDatabase': {'Fn::Not': [{'Fn::Equals': [{'Ref': 'Size'}, 'Large']}]},
    'MaintenanceTasks': {'Fn::Equals': [{'Ref': 'MinTasks'}, '0']},
    'DeletionProtected': {'Fn::Equals': [{'Ref': 'DeletionProtection'}, 'true']},
    'OpsEast': {'Fn::Equals': [{'Ref': 'AWS::Region'}, 'us-east-1']},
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
            oidc_env_prefix='HONUA_GATE_PP_WEST_', oidc_role_claim_type='groups',
            parameters={'Protection': 'Watch', 'DeletionProtection': 'false', 'ConsoleBundleVersion': 'off',
                        'Size': 'Large', 'MinTasks': '0', 'OpsNotificationEmail': 'ops@honua.io'},
        ),
    )


def make_env(**overrides: str) -> dict[str, str]:
    base = {
        'HONUA_GATE_ADMIN_EMAIL': 'launch-stack-gate@honua.io',
        'HONUA_GATE_OIDC_AUTHORITY': OIDC_AUTHORITY, 'HONUA_GATE_OIDC_CLIENT_ID': OIDC_CLIENT_ID,
        'HONUA_GATE_OIDC_CLIENT_SECRET_ARN': OIDC_SECRET_ARN,
        'HONUA_GATE_PP_WEST_OIDC_AUTHORITY': OIDC_AUTHORITY, 'HONUA_GATE_PP_WEST_OIDC_CLIENT_ID': OIDC_CLIENT_ID,
        'HONUA_GATE_PP_WEST_OIDC_CLIENT_SECRET_ARN': OIDC_SECRET_ARN.replace('us-east-1', 'us-west-2'),
    }
    return base | overrides


def _build_outputs(parsed: dict[str, str]) -> list[dict[str, str]]:
    outputs = [
        {'OutputKey': 'HonuaUrl', 'OutputValue': FRONTEND_ORIGIN},
        {'OutputKey': 'SignInIssuerUrl', 'OutputValue': 'https://signin.example.test'},
        {'OutputKey': 'SignInClientId', 'OutputValue': 'client-pub'},
    ]
    if not parsed.get('OidcAuthority'):
        outputs.extend([
            {'OutputKey': 'CognitoUserPoolId', 'OutputValue': 'us-east-1_Pool123'},
            {'OutputKey': 'CognitoHostedUiUrl', 'OutputValue': 'https://honua.auth.us-east-1.amazoncognito.com'},
        ])
    if parsed.get('ConsoleBundleVersion') != 'off':
        outputs.append({'OutputKey': 'ConsoleUrl', 'OutputValue': f'{FRONTEND_ORIGIN}/console/'})
    return outputs


class FakePackageAws:
    """In-memory regional AWS fake recording every created stack's parameters and teardown."""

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
        parsed = {part.split(',', 1)[0].split('=', 1)[1]: part.split(',', 1)[1].split('=', 1)[1]
                  for part in stack_parameters(self.config, image)}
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
            digest = ARM64_DIGEST if arch == 'ARM64' else AMD64_DIGEST
            data['describe-tasks']['tasks'][0]['containers'][0]['imageDigest'] = digest
            return data['describe-tasks']
        if operation == 'get-metric-statistics':
            return data['get-metric-statistics'][args[args.index('--metric-name') + 1]]
        return data[operation]

    def __call__(self, service: str, operation: str, *args: str) -> dict:
        if self.account.answers(service, operation):
            return self.account(service, operation, *args)
        if service == 'cloudformation':
            return self._cloudformation(operation, args)
        return self._runtime_read(operation, args)


def make_fake_deps(template_bytes: bytes, mutate_outputs=None) -> tuple[pp.PackageDeps, list[dict]]:
    state = {'log': [], 'mutate_outputs': mutate_outputs}
    deps = pp.PackageDeps(
        adapter_factory=lambda cfg: FakePackageAws(cfg, template_bytes, state),
        probe_https=lambda _origin: {'responses': []},
        readiness_wait=ReadinessWait(attempts=1, poll_seconds=0, sleep=lambda _s: None),
    )
    return deps, state['log']


def _run_spec(tmp_path, bundle: tuple[bytes, bytes], env: dict[str, str] | None = None) -> pp.RunSpec:
    lock_bytes, template_bytes = bundle
    return pp.RunSpec(
        lock_bytes=lock_bytes, template_bytes=template_bytes,
        template_url='https://templates.example.test/deploy.yaml', cfn_role_arn=CFN_ROLE_ARN,
        run_id='42', run_attempt='1', run_url=RUN_URL, journal_dir=tmp_path / 'journals',
        environ=make_env() if env is None else env,
    )


def test_canonical_catalog_includes_default_cognito_and_distinct_packages():
    catalog = pp.load_canonical_packages()
    names = [pkg.name for pkg in catalog]
    assert len(names) == len(set(names)) and len(catalog) >= 4
    cognito = [pkg for pkg in catalog if pkg.name == 'default-cognito']
    assert len(cognito) == 1 and cognito[0].sign_in == DEFAULT_IDENTITY_PROVIDER
    assert cognito[0].use_template_image is True and cognito[0].parameters == {}
    assert any(pkg.region != 'us-east-1' for pkg in catalog)
    assert any(pkg.sign_in == EXTERNAL_IDENTITY_PROVIDER for pkg in catalog)


def test_default_cognito_package_omits_oidc_and_uses_template_image(tmp_path):
    bundle = make_lock_and_template()
    deps, created = make_fake_deps(bundle[1])
    result = pp.run_parameter_packages(_run_spec(tmp_path, bundle), deps, make_mini_packages())
    assert result['schema'] == pp.CASE_RESULTS_SCHEMA and result['producer'] == pp.PRODUCER
    assert result['candidateLockSha256'] == sha256(bundle[0])
    assert result['cases'][0]['status'] == pp.PASSED
    default_call = next(item for item in created if item['stack_name'].endswith('-default-cognito'))
    assert 'OidcAuthority' not in default_call['params'] and 'ServerImageUri' not in default_call['params']
    assert default_call['params']['AdminEmail'] == 'launch-stack-gate@honua.io'


def test_new_uncovered_template_condition_fails_closed_before_install(tmp_path):
    tpl = make_template_dict()
    tpl['Parameters']['NewFeature'] = {'Type': 'String', 'Default': 'false', 'AllowedValues': ['true', 'false']}
    tpl['Conditions']['NewFeatureOn'] = {'Fn::Equals': [{'Ref': 'NewFeature'}, 'true']}
    bundle = make_lock_and_template(tpl)
    deps, created = make_fake_deps(bundle[1])
    result = pp.run_parameter_packages(_run_spec(tmp_path, bundle), deps, make_mini_packages())
    assert result['cases'][0]['status'] == pp.FAILED
    assert 'NewFeatureOn' in result['cases'][0]['detail'] and created == []


def test_broken_cognito_sign_in_output_fails_closed(tmp_path):
    bundle = make_lock_and_template()

    def drop_cognito(stack_name: str, outputs: list[dict], _params: dict) -> None:
        if stack_name.endswith('-default-cognito'):
            outputs[:] = [o for o in outputs if o['OutputKey'] != 'CognitoHostedUiUrl']

    deps, _ = make_fake_deps(bundle[1], mutate_outputs=drop_cognito)
    result = pp.run_parameter_packages(_run_spec(tmp_path, bundle), deps, make_mini_packages())
    assert result['cases'][0]['status'] == pp.FAILED and 'CognitoHostedUiUrl' in result['cases'][0]['detail']


def test_non_candidate_image_override_and_missing_env_binding_fail_closed(tmp_path):
    bundle = make_lock_and_template()
    deps, created = make_fake_deps(bundle[1])
    bad_pkg = (
        *make_mini_packages()[:1],
        pp.ParameterPackage(
            name='bad-image', region='us-west-2', sign_in=EXTERNAL_IDENTITY_PROVIDER,
            oidc_env_prefix='HONUA_GATE_PP_WEST_',
            parameters={'Protection': 'Watch', 'DeletionProtection': 'false',
                        'ConsoleBundleVersion': 'off', 'Size': 'Large', 'MinTasks': '0'},
            env_bindings={'ServerImageUri': 'HONUA_GATE_PP_WEST_SERVER_IMAGE_URI'},
        ),
    )
    res_missing = pp.run_parameter_packages(_run_spec(tmp_path / 'm', bundle), deps, bad_pkg)
    assert res_missing['cases'][0]['status'] == pp.FAILED and 'HONUA_GATE_PP_WEST_SERVER_IMAGE_URI' in res_missing['cases'][0]['detail']

    wrong_digest = f'123456789012.dkr.ecr.us-west-2.amazonaws.com/honua-server@sha256:{"9" * 64}'
    res_wrong = pp.run_parameter_packages(
        _run_spec(tmp_path / 'w', bundle, make_env(HONUA_GATE_PP_WEST_SERVER_IMAGE_URI=wrong_digest)),
        deps, bad_pkg,
    )
    assert res_wrong['cases'][0]['status'] == pp.FAILED and 'candidate digest' in res_wrong['cases'][0]['detail']
    assert created == []


def test_rule_violation_fails_closed(tmp_path):
    bundle = make_lock_and_template()
    deps, created = make_fake_deps(bundle[1])
    bad = (
        pp.ParameterPackage(name='no-admin-email', region='us-east-1', sign_in=DEFAULT_IDENTITY_PROVIDER,
                            parameters={'AdminEmail': ''}, use_template_image=True),
        make_mini_packages()[1],
    )
    res = pp.run_parameter_packages(_run_spec(tmp_path, bundle), deps, bad)
    assert res['cases'][0]['status'] == pp.FAILED and 'CognitoAdmin' in res['cases'][0]['detail'] and created == []


def test_cleanup_started_packages_deletes_interrupted_stack(tmp_path):
    bundle = make_lock_and_template()
    state = {'log': []}
    holder: dict[str, FakePackageAws] = {}

    def factory(cfg: pp.PackageStackConfig) -> FakePackageAws:
        return holder.setdefault(cfg.region, FakePackageAws(cfg, bundle[1], state))

    spec = _run_spec(tmp_path, bundle)
    resolved = pp.resolve_packages(make_mini_packages()[:1], make_env(), '42-1')[0]
    aws = factory(pp.PackageStackConfig(
        region=resolved.spec.region, template_url=spec.template_url, cfn_role_arn=CFN_ROLE_ARN,
        admin_email=resolved.admin_email, identity_provider=resolved.identity_provider,
        extra_parameters=resolved.parameters,
    ))
    attempt = pp.StackAttempt(spec.journal_dir / 'default-cognito.json', resolved.stack_name,
                              ACCOUNT, 'us-east-1', 'run-42-attempt-1')
    with pp.open_attempt(attempt, IMAGE_REF) as owned:
        owned.begin_create()
        owned.observe(aws, stack_id=aws.create_stack(owned, IMAGE_REF))
    cleaned = pp.cleanup_started_packages(spec, pp.PackageDeps(adapter_factory=factory))
    assert cleaned == [resolved.stack_name] and aws.deleted == [resolved.stack_name]
