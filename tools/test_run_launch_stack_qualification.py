"""Unit tests for the disposable Launch Stack qualification producer and workflow."""
from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path
import subprocess

import pytest

import candidate_lock_fake as candidate_lock
import emit_live_promise_receipts as emitter
from launch_stack_aws import IdentityProviderConfig, disable_deletion_protection
from launch_stack_https import HttpsObservationError, observe_hardened_https
from launch_stack_observations import ObservationError, ReadinessPendingError
from leftover_account_fake import LeftoverAccount
import run_launch_stack_qualification as driver
from test_launch_stack_observations import FakeAws

SHA = 'a' * 40
INDEX_DIGEST = 'sha256:' + 'b' * 64
LOCK_DIGEST = 'sha256:' + 'c' * 64
AMD64_DIGEST = 'sha256:' + 'd' * 64
ARM64_DIGEST = 'sha256:' + 'e' * 64
IMAGE_REPO = 'ghcr.io/honua-io/honua-server'
IMAGE_REF = f'{IMAGE_REPO}@{INDEX_DIGEST}'
STACK = 'honua-gate-ls-42-1'
STACK_ID = f'arn:aws:cloudformation:us-east-1:000000000000:stack/{STACK}/00000000-0000-0000-0000-000000000001'
TEMPLATE_URL = 'https://templates.example.test/deploy.yaml'
CFN_ROLE_ARN = 'arn:aws:iam::000000000000:role/honua-gate-cfn'
FRONTEND_ORIGIN = 'https://d111111abcdef8.cloudfront.net'
REVISION = 'arn:aws:ecs:us-east-1:000000000000:task-definition/server:3'
NO_HEALTHY_ALARM = f'{STACK}-ops-NoHealthyTargets'
UNHEALTHY_ALARM = f'{STACK}-ops-UnhealthyTargets'


def _hardened_resources() -> list[dict]:
    entries = (
        ('Cluster', 'AWS::ECS::Cluster', 'cluster'),
        ('Service', 'AWS::ECS::Service', 'service'),
        ('ServerTask', 'AWS::ECS::TaskDefinition', REVISION),
        ('Targets', 'AWS::ElasticLoadBalancingV2::TargetGroup', 'targets'),
        ('WebAcl', 'AWS::WAFv2::WebACL', 'web-acl-1'),
        ('Distribution', 'AWS::CloudFront::Distribution', 'dist-1'),
        ('Database', 'AWS::RDS::DBInstance', 'db-honua-1'),
        ('Alb', 'AWS::ElasticLoadBalancingV2::LoadBalancer', 'alb-arn-1'),
        ('InstallProtection', 'Custom::InstallProtection', 'install-protection-1'),
        ('ConsoleBundle', 'Custom::VerifiedConsoleBundle', 'console-bundle-1'),
        ('LogsEndpoint', 'AWS::EC2::VPCEndpoint', 'vpce-1'),
        ('OpsAlarmNoHealthyTargets', 'AWS::CloudWatch::Alarm', NO_HEALTHY_ALARM),
        ('OpsAlarmUnhealthyTargets', 'AWS::CloudWatch::Alarm', UNHEALTHY_ALARM),
    )
    return [{'LogicalResourceId': logical, 'ResourceType': kind,
             'PhysicalResourceId': physical, 'ResourceStatus': 'CREATE_COMPLETE'}
            for logical, kind, physical in entries]


class FakeQualificationAws(FakeAws):
    """In-memory AWS control-plane fixture covering create, observe, unprotect, and delete."""

    def __init__(self) -> None:
        from test_cfn_template import hardened_template
        super().__init__()
        stack = self.data['describe-stacks']['Stacks'][0]
        stack['StackName'] = STACK
        stack['StackId'] = STACK_ID
        stack['Parameters'] = [
            {'ParameterKey': 'Protection', 'ParameterValue': 'Contain'},
            {'ParameterKey': 'DatabaseDeletionProtection', 'ParameterValue': 'true'},
            {'ParameterKey': 'WatchdogMode', 'ParameterValue': 'NotifyOnly'},
            {'ParameterKey': 'CpuArchitecture', 'ParameterValue': 'ARM64'},
            {'ParameterKey': 'ServerImageUri', 'ParameterValue': IMAGE_REF},
            {'ParameterKey': 'WebAclArn', 'ParameterValue': ''},
        ]
        stack['Outputs'] = [
            {'OutputKey': 'ProtectionStage', 'OutputValue': 'Contain'},
            {'OutputKey': 'HonuaUrl', 'OutputValue': FRONTEND_ORIGIN},
            {'OutputKey': 'ConsoleUrl', 'OutputValue': f'{FRONTEND_ORIGIN}/console/'},
            {'OutputKey': 'ConsoleObjectPrefix', 'OutputValue': 'console/2026.1-rc.2/console/'},
        ]
        self.data['list-stack-resources'] = {'StackResourceSummaries': _hardened_resources()}
        self.data['get-template'] = {'TemplateBody': hardened_template()}
        self.data['describe-alarms'] = {'MetricAlarms': [
            {
                'AlarmName': NO_HEALTHY_ALARM, 'StateValue': 'OK',
                'Namespace': 'AWS/ApplicationELB', 'MetricName': 'HealthyHostCount',
                'Dimensions': [{'Name': 'LoadBalancer', 'Value': 'app/alb/1'}, {'Name': 'TargetGroup', 'Value': 'targets'}],
            },
            {
                'AlarmName': UNHEALTHY_ALARM, 'StateValue': 'OK',
                'Namespace': 'AWS/ApplicationELB', 'MetricName': 'UnHealthyHostCount',
                'Dimensions': [{'Name': 'LoadBalancer', 'Value': 'app/alb/1'}, {'Name': 'TargetGroup', 'Value': 'targets'}],
            },
        ]}
        self.data['describe-tasks']['tasks'][0]['containers'][0]['imageDigest'] = ARM64_DIGEST
        self.db_protected = True
        self.alb_protected = True
        self.retained = False
        self.delete_count = 0
        self.create_count = 0
        self.unprotected_db = False
        self.unprotected_alb = False
        self.account = LeftoverAccount()

    def scope(self) -> tuple[str, str]:
        return '000000000000', 'us-east-1'

    def prepare_delete(self, stack_id: str) -> None:
        disable_deletion_protection(self, stack_id, sleep=lambda _s: None)

    def create_stack(self, owned, image: str) -> str:
        assert owned.stack_name == STACK and image == IMAGE_REF
        self.create_count += 1
        self.data['describe-stacks']['Stacks'][0]['Tags'].extend(owned.tags)
        return STACK_ID

    def _delete_stack(self) -> dict:
        assert not self.db_protected and not self.alb_protected
        self.delete_count += 1
        self.data['describe-stacks']['Stacks'][0]['StackStatus'] = 'DELETE_COMPLETE'
        status = 'DELETE_SKIPPED' if self.retained else 'DELETE_COMPLETE'
        for item in self.data['list-stack-resources']['StackResourceSummaries']:
            item['ResourceStatus'] = status
        return {}

    def _update_stack(self, args: tuple[str, ...]) -> dict:
        assert '--use-previous-template' in args
        assert 'Key=HonuaGate,Value=true' in args
        assert 'ParameterKey=Protection,ParameterValue=Watch' in args
        assert 'ParameterKey=DatabaseDeletionProtection,ParameterValue=false' in args
        self.db_protected = False
        self.alb_protected = False
        self.unprotected_db = True
        self.unprotected_alb = True
        stack = self.data['describe-stacks']['Stacks'][0]
        stack['StackStatus'] = 'UPDATE_COMPLETE'
        stack['Parameters'] = [
            {'ParameterKey': 'Protection', 'ParameterValue': 'Watch'},
            {'ParameterKey': 'DatabaseDeletionProtection', 'ParameterValue': 'false'},
            {'ParameterKey': 'WatchdogMode', 'ParameterValue': 'NotifyOnly'},
            {'ParameterKey': 'ServerImageUri', 'ParameterValue': IMAGE_REF},
        ]
        return {'StackId': STACK_ID}

    def _handle_mutation(self, operation: str, args: tuple[str, ...]) -> dict | None:
        if operation == 'wait':
            return {}
        if operation == 'update-stack':
            return self._update_stack(args)
        if operation == 'delete-stack':
            return self._delete_stack()
        return None

    def __call__(self, *command: str) -> dict:
        service, operation, *args = command
        self.calls.append((service, operation, tuple(args)))
        if self.account.answers(service, operation):
            return self.account(service, operation, *args)
        if operation == 'list-stacks':
            return {'StackSummaries': [{'StackName': STACK, 'StackId': STACK_ID}]}
        assert service not in ('elbv2', 'rds', 'cloudfront')
        assert (service, operation) != ('ecs', 'describe-task-definition')
        result = self._handle_mutation(operation, tuple(args))
        if result is not None:
            return result
        if operation == 'get-metric-statistics':
            metric = args[args.index('--metric-name') + 1]
            return copy.deepcopy(self.data[operation][metric])
        return copy.deepcopy(self.data[operation])


def _config(tmp_path: Path, **overrides) -> driver.QualificationConfig:
    base = {
        'server_sha': SHA, 'server_digest': INDEX_DIGEST, 'platform_lock_digest': LOCK_DIGEST,
        'stack_name': STACK, 'template_url': TEMPLATE_URL, 'cfn_role_arn': CFN_ROLE_ARN,
        'attempt_id': 'run-42-attempt-1', 'journal_path': tmp_path / 'journal/attempt.json',
        'output_dir': tmp_path / 'proof',
    }
    base.update(overrides)
    return driver.QualificationConfig(**base)


def _measurement(**overrides) -> driver.ImageMeasurement:
    base = {
        'image_ref': IMAGE_REF, 'index_digest': INDEX_DIGEST,
        'platform_digests': {'amd64': AMD64_DIGEST, 'arm64': ARM64_DIGEST},
        'platform_sizes': {'amd64': 250_000_000, 'arm64': 260_000_000},
        'published_aot': True, 'default_image': 'postgis-only',
    }
    base.update(overrides)
    return driver.ImageMeasurement(**base)


def _deps(aws: FakeQualificationAws, **overrides) -> driver.QualificationDeps:
    ticks = iter([100.0, 970.0])
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    base = {
        'aws': aws, 'inspect_image': lambda _cfg: _measurement(),
        'probe_https': lambda _o: {'responses': [{'path': '/console/', 'status': 200},
                                                 {'path': '/healthz/ready', 'status': 200}]},
        'clock': lambda: next(ticks), 'utc_now': lambda: now, 'sleep': lambda _s: None,
    }
    base.update(overrides)
    return driver.QualificationDeps(**base)


def test_round_trip_emits_proof_accepted_by_live_promise_receipt_emitter(tmp_path, monkeypatch):
    aws = FakeQualificationAws()
    package = tmp_path / 'package'
    template_sha256 = candidate_lock.write_package(package, aws.data['get-template']['TemplateBody'])
    lock_digest = candidate_lock.write_lock(tmp_path / 'proof', template_sha256)
    config = _config(tmp_path, platform_lock_digest=lock_digest, qualification_package=package,
                     installer_sha=candidate_lock.INSTALLER_SHA)
    proof = driver.run_qualification(config, _deps(aws))

    assert proof['stackName'] == STACK and proof['orchestrator'] == 'ecs'
    assert proof['redis'] is False and proof['defaultImage'] == 'postgis-only'
    assert proof['protectionProfile'] == 'Hardened' and proof['publishedAotImage'] is True
    assert proof['imageSizeBytes'] == 260_000_000 and proof['installConsoleMinutes'] == 14.5
    assert proof['imageSizeMethod'] == 'verified-uncompressed-layer-bytes'
    assert proof['cleanup'] == {'stackStatus': 'DELETE_COMPLETE', 'remainingResources': []}
    assert aws.create_count == aws.delete_count == 1
    assert aws.unprotected_db and aws.unprotected_alb
    encoded = (config.output_dir / 'launch-stack-proof.json').read_text(encoding='utf-8')
    assert '000000000000' not in encoded and 'arn:aws:' not in encoded

    monkeypatch.chdir(tmp_path)
    assert emitter.main([
        'launch-stack', '--proof-dir', 'proof', '--server-sha', SHA,
        '--server-digest', INDEX_DIGEST, '--lock-digest', lock_digest, '--out', 'receipts',
    ]) == 0
    for receipt in ('cloud-launch-stack.json', 'cloud-image-aot.json',
                    'security-hardened.json', 'install-console.json', 'release-notes.md'):
        assert (tmp_path / 'receipts' / receipt).is_file()
    assert '<!-- honua-outcome:install-console --> 14.5 minutes' in (tmp_path / 'receipts/release-notes.md').read_text()


def test_a_stack_created_from_another_template_leaves_no_proof_and_is_deleted(tmp_path):
    aws = FakeQualificationAws()
    package = tmp_path / 'package'
    candidate_lock.write_package(package, {'Resources': {}})
    config = _config(tmp_path, qualification_package=package, installer_sha=candidate_lock.INSTALLER_SHA)
    with pytest.raises(ObservationError, match=f'^{STACK}: .*template'):
        driver.run_qualification(config, _deps(aws))
    assert aws.delete_count == 1
    assert not (config.output_dir / 'launch-stack-proof.json').exists()


def test_kept_stack_writes_its_url_and_install_facts_without_deleting(tmp_path):
    aws = FakeQualificationAws()
    config = _config(tmp_path, keep_stack=True)
    installed = driver.run_qualification(config, _deps(aws))

    assert installed['stackUrl'].startswith('https://')
    assert installed['stackName'] == STACK and installed['protectionProfile'] == 'Hardened'
    assert 'cleanup' not in installed
    assert aws.create_count == 1 and aws.delete_count == 0
    assert not (config.output_dir / 'launch-stack-proof.json').exists()
    encoded = (config.output_dir / 'launch-stack-install.json').read_text(encoding='utf-8')
    assert '000000000000' not in encoded and 'arn:aws:' not in encoded


def test_teardown_runs_and_disables_protection_when_console_probe_fails(tmp_path):
    aws = FakeQualificationAws()
    config = _config(tmp_path)

    def fail_probe(_origin: str) -> dict:
        raise HttpsObservationError('missing HSTS')

    with pytest.raises(ObservationError, match='HTTPS endpoints'):
        driver.run_qualification(config, _deps(aws, probe_https=fail_probe))
    assert aws.create_count == aws.delete_count == 1
    assert aws.unprotected_db and aws.unprotected_alb
    assert not (config.output_dir / 'launch-stack-proof.json').exists()


def test_teardown_runs_when_running_task_digest_mismatches_candidate(tmp_path):
    aws = FakeQualificationAws()
    aws.data['describe-tasks']['tasks'][0]['containers'][0]['imageDigest'] = 'sha256:' + 'f' * 64
    config = _config(tmp_path)

    with pytest.raises(ObservationError, match='platform digest'):
        driver.run_qualification(config, _deps(aws))
    assert aws.create_count == aws.delete_count == 1
    assert not (config.output_dir / 'launch-stack-proof.json').exists()


@pytest.mark.parametrize('mode', ['elasticache', 'task-env', 'task-env-conditional'])
def test_redis_detected_fails_closed_and_tears_down_stack(tmp_path, mode):
    aws = FakeQualificationAws()
    if mode == 'elasticache':
        aws.data['list-stack-resources']['StackResourceSummaries'].append({
            'LogicalResourceId': 'Cache', 'ResourceType': 'AWS::ElastiCache::CacheCluster',
            'PhysicalResourceId': 'cache-1', 'ResourceStatus': 'CREATE_COMPLETE',
        })
    else:
        env = aws.data['get-template']['TemplateBody']['Resources']['ServerTask']['Properties'][
            'ContainerDefinitions'][0]['Environment']
        entry = {'Name': 'ConnectionStrings__Redis', 'Value': 'redis://internal:6379'}
        env.append({'Fn::If': ['ProtectionWatch', entry, {'Ref': 'AWS::NoValue'}]}
                   if mode == 'task-env-conditional' else entry)
    config = _config(tmp_path)

    with pytest.raises(ObservationError, match='Redis'):
        driver.run_qualification(config, _deps(aws))
    assert aws.delete_count == 1
    assert not (config.output_dir / 'launch-stack-proof.json').exists()


@pytest.mark.parametrize('case', [
    ('stack_name', 'production', 'honua-gate-'),
    ('stack_name', 'honua-gate-', 'honua-gate-'),
    ('server_sha', 'not-a-sha', 'server_sha'),
    ('server_digest', 'sha256:short', 'server_digest'),
    ('platform_lock_digest', 'md5:abc', 'platform_lock_digest'),
    ('template_url', 'http://insecure.example/deploy.yaml', 'https'),
    ('cfn_role_arn', '', 'HONUA_GATE_CFN_ROLE_ARN'),
    ('console_bundle_version', 'off', 'console_bundle_version'),
    ('identity_provider', IdentityProviderConfig(provider='External'), 'External identity provider'),
    ('identity_provider', IdentityProviderConfig(oidc_authority='https://idp.example.test/pool'),
     'External identity provider'),
])
def test_invalid_inputs_fail_closed_before_aws_calls(tmp_path, case):
    field, value, pattern = case
    aws = FakeQualificationAws()
    with pytest.raises(ObservationError, match=pattern):
        driver.run_qualification(_config(tmp_path, **{field: value}), _deps(aws))
    assert aws.create_count == 0 and not aws.calls


@pytest.mark.parametrize('case', [
    ({'platform_sizes': {'amd64': 250_000_000, 'arm64': 370_000_001}}, 'arm64'),
    ({'platform_sizes': {'amd64': 0, 'arm64': 260_000_000}}, 'amd64'),
    ({'platform_sizes': {'amd64': 250_000_000}}, 'every runnable platform'),
    ({'published_aot': False}, 'native-aot'),
    ({'default_image': 'with-redis'}, 'postgis-only'),
    ({'index_digest': 'sha256:' + '9' * 64}, 'differs'),
])
def test_bad_image_measurement_fails_closed_before_stack_create(tmp_path, case):
    bad_measurement, pattern = case
    aws = FakeQualificationAws()
    with pytest.raises(ObservationError, match=pattern):
        driver.run_qualification(_config(tmp_path),
                                 _deps(aws, inspect_image=lambda _c: _measurement(**bad_measurement)))
    assert aws.create_count == 0 and not aws.calls


def test_inspect_ghcr_image_validates_both_amd64_and_arm64_variants(tmp_path):
    from test_release_image_budget import _write_oci_archive

    pulled = []
    layers = {AMD64_DIGEST: [b'a' * 24_000, b'b' * 6_000], ARM64_DIGEST: [b'c' * 26_500]}
    config_ids = {}
    for digest, variant_layers in layers.items():
        config_ids[digest] = _write_oci_archive(
            tmp_path / f'{digest.split(":")[1]}.tar',
            variant_layers,
            'application/vnd.oci.image.layer.v1.tar+gzip',
        )

    def fake_docker(argv, **_kwargs):
        if argv[1] == 'pull':
            pulled.append((argv[4], argv[5]))
            return subprocess.CompletedProcess(argv, 0, '', '')
        if argv[1:3] == ['image', 'save']:
            out_path = Path(argv[argv.index('--output') + 1])
            digest = argv[-1].split('@')[1]
            out_path.write_bytes((tmp_path / f'{digest.split(":")[1]}.tar').read_bytes())
            return subprocess.CompletedProcess(argv, 0, '', '')
        ref = argv[3]
        digest = ref.split('@')[1]
        doc = [{'Id': config_ids[digest], 'RepoDigests': [ref], 'Size': 128_000_000, 'Config': {'Labels': {
            'org.opencontainers.image.revision': SHA,
            'honua.runtime.compilation': 'native-aot',
            'honua.store.profile': 'postgis',
        }}}]
        return subprocess.CompletedProcess(argv, 0, json.dumps(doc), '')

    measured = driver.inspect_ghcr_image(
        _config(tmp_path),
        inspector=lambda _r, _d: {'amd64': AMD64_DIGEST, 'arm64': ARM64_DIGEST},
        runner=fake_docker,
    )
    assert pulled == [('linux/amd64', f'{IMAGE_REPO}@{AMD64_DIGEST}'),
                      ('linux/arm64', f'{IMAGE_REPO}@{ARM64_DIGEST}')]
    assert measured.platform_sizes == {'amd64': 30_000, 'arm64': 26_500}


def _break_hardened_control(aws: FakeQualificationAws, control: str) -> None:
    tpl_res = aws.data['get-template']['TemplateBody']['Resources']
    items = aws.data['list-stack-resources']['StackResourceSummaries']
    stack = aws.data['describe-stacks']['Stacks'][0]
    breakers = {
        'db-unprotected': lambda: tpl_res['InstallProtection']['Properties'].__setitem__('ProtectDatabase', 'false'),
        'alb-unprotected': lambda: tpl_res['InstallProtection']['Properties'].__setitem__('ProtectLoadBalancer', 'false'),
        'alb-public': lambda: tpl_res['Alb']['Properties'].__setitem__('Scheme', 'internet-facing'),
        'no-waf-on-cf': lambda: tpl_res['Distribution']['Properties']['DistributionConfig'].__setitem__(
            'WebACLId', {'Ref': 'AWS::NoValue'},
        ),
        'no-bot-control': lambda: tpl_res['WebAcl']['Properties'].__setitem__('Rules', []),
        'no-console-bundle': lambda: aws.data['list-stack-resources'].__setitem__(
            'StackResourceSummaries', [r for r in items if r['ResourceType'] != 'Custom::VerifiedConsoleBundle'],
        ),
        'no-console-prefix': lambda: stack.__setitem__(
            'Outputs', [o for o in stack['Outputs'] if o['OutputKey'] != 'ConsoleObjectPrefix'],
        ),
        'no-vpce': lambda: aws.data['list-stack-resources'].__setitem__(
            'StackResourceSummaries', [r for r in items if r['ResourceType'] != 'AWS::EC2::VPCEndpoint'],
        ),
    }
    breakers[control]()


@pytest.mark.parametrize('control', [
    'db-unprotected', 'alb-unprotected', 'alb-public', 'no-waf-on-cf',
    'no-bot-control', 'no-console-bundle', 'no-console-prefix', 'no-vpce',
])
def test_missing_hardened_control_fails_closed_and_tears_down(tmp_path, control):
    aws = FakeQualificationAws()
    _break_hardened_control(aws, control)
    with pytest.raises(ObservationError):
        driver.run_qualification(_config(tmp_path), _deps(aws))
    assert aws.delete_count == 1


def test_retained_resource_during_teardown_fails_and_leaves_no_proof(tmp_path):
    aws = FakeQualificationAws()
    aws.retained = True
    config = _config(tmp_path)
    with pytest.raises(ObservationError, match='resource deletion'):
        driver.run_qualification(config, _deps(aws))
    assert aws.delete_count == 1
    assert not (config.output_dir / 'launch-stack-proof.json').exists()


def _keep_final_snapshot(aws):
    aws.data['get-template']['TemplateBody']['Resources']['Database']['DeletionPolicy'] = 'Snapshot'
    aws.account.add_snapshot('final', 'db-honua-1', '2026-12-20T10:00:00+00:00')


FINAL_SNAPSHOT = {'type': 'AWS::RDS::DBSnapshot', 'logicalId': 'Database', 'name': 'final',
                  'state': 'kept', 'accepted': True}


def test_the_proof_lists_what_the_template_keeps(tmp_path):
    aws = FakeQualificationAws()
    _keep_final_snapshot(aws)
    config = _config(tmp_path)
    driver.run_qualification(config, _deps(aws))
    written = json.loads((config.output_dir / 'launch-stack-proof.json').read_text(encoding='utf-8'))
    assert written['cleanup'] == {'stackStatus': 'DELETE_COMPLETE', 'remainingResources': [FINAL_SNAPSHOT]}


def test_an_undocumented_leftover_or_an_unreadable_one_leaves_no_proof(tmp_path):
    undocumented, unreadable = FakeQualificationAws(), FakeQualificationAws()
    undocumented.account.buckets = {f'{STACK}-stray': None}
    unreadable.account.errors = {'describe-db-snapshots': 'ThrottlingException'}
    for name, aws, reason in (('undocumented', undocumented, f'AWS::S3::Bucket {STACK}-stray'),
                              ('unreadable', unreadable, 'snapshots of Database .*ThrottlingException')):
        config = _config(tmp_path / name)
        with pytest.raises(ObservationError, match=reason):
            driver.run_qualification(config, _deps(aws))
        assert not (config.output_dir / 'launch-stack-proof.json').exists()


@pytest.mark.parametrize('cleanup', [
    {'stackStatus': 'DELETE_COMPLETE'}, {'stackStatus': 'DELETE_FAILED', 'remainingResources': []},
    {'stackStatus': 'DELETE_COMPLETE', 'remainingResources': [{**FINAL_SNAPSHOT, 'accepted': False}]}])
def test_no_proof_is_built_from_a_cleanup_that_did_not_look_or_was_not_accepted(tmp_path, cleanup):
    with pytest.raises(ObservationError):
        driver._build_proof(_config(tmp_path), _measurement(), {'cleanup': cleanup})


def test_cleanup_only_is_noop_when_not_started_and_deletes_when_started(tmp_path):
    aws = FakeQualificationAws()
    config = _config(tmp_path)
    assert driver.cleanup_if_started(config, _deps(aws)) is None
    assert not aws.calls

    attempt = driver.StackAttempt(config.journal_path, STACK, '000000000000', 'us-east-1', config.attempt_id)
    with driver.open_attempt(attempt, IMAGE_REF) as owned:
        owned.begin_create()
        aws.create_stack(owned, IMAGE_REF)
        owned.observe(aws, stack_id=STACK_ID)
    cleanup = driver.cleanup_if_started(config, _deps(aws))
    assert cleanup['stackStatus'] == 'DELETE_COMPLETE' and cleanup['remainingResources'] == []
    assert aws.delete_count == 1


def test_round_trip_with_external_idp_omits_oidc_config_from_proof(tmp_path):
    aws = FakeQualificationAws()
    idp = IdentityProviderConfig(
        provider='External',
        oidc_authority='https://idp.example.test/pool',
        oidc_client_id='client-12345',
        oidc_client_secret_arn='arn:aws:secretsmanager:us-east-1:000000000000:secret:honua-gate-idp-AbCdEf',
    )
    config = _config(tmp_path, identity_provider=idp)
    proof = driver.run_qualification(config, _deps(aws))
    assert proof['cleanup'] == {'stackStatus': 'DELETE_COMPLETE', 'remainingResources': []}
    encoded = (config.output_dir / 'launch-stack-proof.json').read_text(encoding='utf-8')
    for sensitive in ('000000000000', 'arn:aws:', 'idp.example.test', 'client-12345'):
        assert sensitive not in encoded


def test_round_trip_rejects_hardened_console_403_and_accepts_200_with_security_headers(tmp_path):
    aws = FakeQualificationAws()
    hsts = ('Strict-Transport-Security', 'max-age=31536000; includeSubDomains; preload')
    console_headers = [
        hsts, ('X-Frame-Options', 'SAMEORIGIN'),
        ('X-Content-Type-Options', 'nosniff'), ('Content-Security-Policy', "default-src 'self'"),
    ]
    seen_headers: list[dict | None] = []

    def transport_403(url: str, *, follow_redirects: bool, headers: dict | None = None) -> dict:
        assert follow_redirects is False
        if url.endswith('/console/'):
            return {'url': url, 'status': 403, 'redirected': False,
                    'headers': [('Server', 'CloudFront'), *console_headers]}
        return {'url': url, 'status': 200, 'redirected': False, 'headers': [hsts]}

    deps_403 = _deps(aws, probe_https=lambda origin: observe_hardened_https(transport_403, origin))
    with pytest.raises(ObservationError, match='HTTPS endpoints did not become ready'):
        driver.run_qualification(_config(tmp_path / 'fail403'), deps_403)
    assert aws.delete_count == 1

    aws_ok = FakeQualificationAws()

    def transport_200(url: str, *, follow_redirects: bool, headers: dict | None = None) -> dict:
        assert follow_redirects is False
        if url.endswith('/console/'):
            seen_headers.append(headers)
            return {'url': url, 'status': 200, 'redirected': False, 'headers': console_headers}
        return {'url': url, 'status': 200, 'redirected': False, 'headers': [hsts]}

    deps_ok = _deps(aws_ok, probe_https=lambda origin: observe_hardened_https(transport_200, origin))
    proof = driver.run_qualification(_config(tmp_path / 'ok200'), deps_ok)
    assert proof['protectionProfile'] == 'Hardened' and aws_ok.delete_count == 1
    assert seen_headers and seen_headers[0] is not None and 'User-Agent' in seen_headers[0]


def test_round_trip_waits_for_transient_readiness_alarm_to_clear(tmp_path):
    class TransientAlarmAws(FakeQualificationAws):
        def __init__(self) -> None:
            super().__init__()
            self.alarm_reads = 0

        def __call__(self, *command: str) -> dict:
            result = super().__call__(*command)
            if command[1] == 'describe-alarms':
                self.alarm_reads += 1
                if self.alarm_reads == 1:
                    result['MetricAlarms'][0]['StateValue'] = 'ALARM'
            return result

    aws = TransientAlarmAws()
    sleeps: list[float] = []
    proof = driver.run_qualification(_config(tmp_path), _deps(aws, sleep=sleeps.append))
    assert proof['cleanup'] == {'stackStatus': 'DELETE_COMPLETE', 'remainingResources': []}
    assert aws.alarm_reads == 2
    assert sleeps == [driver.READINESS_WAIT_POLL_SECONDS]
    assert aws.delete_count == 1


def test_persistent_readiness_alarm_exhausts_driver_wait_and_tears_down(tmp_path):
    aws = FakeQualificationAws()
    aws.data['describe-alarms']['MetricAlarms'][0]['StateValue'] = 'ALARM'
    sleeps: list[float] = []
    config = _config(tmp_path)
    with pytest.raises(ReadinessPendingError, match='ALARM state'):
        driver.run_qualification(config, _deps(aws, sleep=sleeps.append))
    assert sum(op == 'describe-alarms' for _, op, _ in aws.calls) == driver.READINESS_WAIT_ATTEMPTS
    assert sleeps == [driver.READINESS_WAIT_POLL_SECONDS] * (driver.READINESS_WAIT_ATTEMPTS - 1)
    assert aws.delete_count == 1
    assert not (config.output_dir / 'launch-stack-proof.json').exists()


def test_structural_readiness_mismatch_fails_without_driver_retries(tmp_path):
    aws = FakeQualificationAws()
    aws.data['describe-alarms']['MetricAlarms'][0]['Dimensions'][1]['Value'] = 'other-targets'
    sleeps: list[float] = []
    config = _config(tmp_path)
    with pytest.raises(ObservationError, match='do not match stack target group') as exc_info:
        driver.run_qualification(config, _deps(aws, sleep=sleeps.append))
    assert not isinstance(exc_info.value, ReadinessPendingError)
    assert sleeps == []
    assert sum(op == 'describe-alarms' for _, op, _ in aws.calls) == 1
    assert aws.delete_count == 1
    assert not (config.output_dir / 'launch-stack-proof.json').exists()


def test_strict_https_transport_reuses_connections_and_caps_reads(monkeypatch):
    created: list[object] = []

    class FakeResponse:
        def __init__(self, payload: bytes) -> None:
            self.status, self.headers, self.will_close, self._payload = 200, {}, False, payload

        def read(self, amt: int | None = None) -> bytes:
            return self._payload if amt is None else self._payload[:amt]

    responses = [FakeResponse(b'abcd'), FakeResponse(b'1234567890'), FakeResponse(b'ok')]

    class FakeHttpsConnection:
        def __init__(self, host, port, **kwargs) -> None:
            self.host, self.port, self.closed, self.requests = host, port, False, []
            created.append(self)

        def request(self, method, path, headers=None) -> None:
            self.requests.append((method, path, dict(headers or {})))

        def getresponse(self) -> FakeResponse:
            return responses.pop(0)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(driver.http.client, 'HTTPSConnection', FakeHttpsConnection)
    with driver._StrictHttpsTransport() as transport:
        first = transport('https://console.example.test/console/', follow_redirects=False, max_bytes=4)
        second = transport('https://console.example.test/console/big.js', follow_redirects=False, max_bytes=4)
        third = transport('https://console.example.test/console/ok.js', follow_redirects=False, max_bytes=2)
    assert (first['body'], second['body'], third['body']) == (b'abcd', b'12345', b'ok')
    assert len(created) == 2 and len(created[0].requests) == 2 and created[0].closed
    assert len(created[1].requests) == 1 and created[1].closed
