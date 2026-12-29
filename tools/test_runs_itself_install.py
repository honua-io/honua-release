"""Fresh default installs for Runs-Itself qualification; never calls AWS."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest
import yaml

from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError
from leftover_account_fake import LeftoverAccount
import runs_itself_install as installer

ACCOUNT = '000000000000'
CFN_ROLE = f'arn:aws:iam::{ACCOUNT}:role/HonuaGateCloudFormation'
IMAGE = 'ghcr.io/honua-io/honua-server@sha256:' + 'b' * 64
RUN = '48475515550'
ENVIRONMENT = {'HONUA_GATE_CFN_ROLE_ARN': CFN_ROLE, 'HONUA_GATE_ADMIN_EMAIL': 'gate@example.org'}
NOTHING_LEFT = {'stackStatus': 'DELETE_COMPLETE', 'remainingResources': []}


def _config(tmp_path: Path, **overrides) -> installer.InstallConfig:
    harness = tmp_path / 'harness'
    template = harness / installer.TEMPLATE_PATH
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(yaml.safe_dump({'Parameters': {'WatchdogMode': {'Default': 'Act'}}, 'Resources': {
        'TaskRole': {'Type': 'AWS::IAM::Role', 'Properties': {'AssumeRolePolicyDocument': {}}},
        'ExecutionRole': {'Type': 'AWS::IAM::Role'},
        'OpsTopic': {'Type': 'AWS::SNS::Topic'},
        'ProtectionTrail': {'Type': 'AWS::CloudTrail::Trail', 'DeletionPolicy': 'RetainExceptOnCreate',
                            'UpdateReplacePolicy': 'Retain'},
    }}))
    values = {'run_id': RUN, 'image': IMAGE, 'cfn_role_arn': CFN_ROLE, 'admin_email': 'gate@example.org',
              'harness_dir': harness, 'journal_dir': tmp_path / 'install', **overrides}
    return installer.InstallConfig(**values)


class FakeAws:
    """CloudFormation that creates, waits, and deletes the stacks the installer asks for."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.stacks: dict[str, dict] = {}
        self.fail_create: set[str] = set()
        self.account = LeftoverAccount()
        self.kept_topics = False

    def scope(self):
        return ACCOUNT, 'us-east-1'

    def prepare_delete(self, stack_id: str) -> None:
        self.calls.append(('prepare-delete', self._name(stack_id)))

    def _stack_id(self, name: str) -> str:
        return f'arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/{name}/12345678-1234-1234-1234-123456789012'

    def _name(self, ref: str) -> str:
        return ref.split('/')[1] if ref.startswith('arn:') else ref

    def __call__(self, *command: str) -> dict:
        self.calls.append(command)
        service, operation, *args = command
        if self.account.answers(service, operation):
            return self.account(service, operation, *args)
        if operation == 'list-stacks':
            return {'StackSummaries': [{'StackName': name, 'StackId': self._stack_id(name)} for name in self.stacks]}
        if operation == 'get-template':
            return {'TemplateBody': {'Resources': {'OpsTopic': {
                'Type': 'AWS::SNS::Topic', 'DeletionPolicy': 'Retain' if self.kept_topics else 'Delete'}}}}
        if operation == 'create-stack':
            name = args[args.index('--stack-name') + 1]
            tags = [dict(item.split(',', 1)[i].split('=', 1) for i in (0, 1)) for item in
                    args[args.index('--tags') + 1:] if item.startswith('Key=')]
            tags = [{'Key': t['Key'], 'Value': t['Value']} for t in tags]
            status = 'ROLLBACK_COMPLETE' if name in self.fail_create else 'CREATE_COMPLETE'
            self.stacks[name] = {'StackId': self._stack_id(name), 'StackName': name, 'StackStatus': status,
                                 'Tags': tags, 'Parameters': [],
                                 'Outputs': [{'OutputKey': 'TapQueueUrl', 'OutputValue': f'https://sqs/{name}'}]}
            return {'StackId': self._stack_id(name)}
        if operation == 'describe-stacks':
            name = self._name(args[args.index('--stack-name') + 1])
            if name not in self.stacks:
                raise AwsCommandError('aws cloudformation describe-stacks failed (ValidationError)', 'ValidationError')
            return {'Stacks': [self.stacks[name]]}
        if operation == 'wait':
            name = self._name(args[args.index('--stack-name') + 1])
            if args[0] == 'stack-create-complete' and self.stacks[name]['StackStatus'] != 'CREATE_COMPLETE':
                raise AwsCommandError('aws cloudformation wait failed')
            return {}
        if operation == 'list-stack-resources':
            name = self._name(args[args.index('--stack-name') + 1])
            deleted = 'DELETE_SKIPPED' if self.kept_topics else 'DELETE_COMPLETE'
            status = deleted if self.stacks[name]['StackStatus'] == 'DELETE_COMPLETE' else 'CREATE_COMPLETE'
            return {'StackResourceSummaries': [{'LogicalResourceId': 'OpsTopic', 'ResourceType': 'AWS::SNS::Topic', 'ResourceStatus': status,
                                                'PhysicalResourceId': f'arn:aws:sns:us-east-1:{ACCOUNT}:{name}-operations'}]}
        if operation == 'delete-stack':
            self.stacks[self._name(args[args.index('--stack-name') + 1])]['StackStatus'] = 'DELETE_COMPLETE'
        return {}

    def created(self) -> list[str]:
        return [c[c.index('--stack-name') + 1] for c in self.calls if c[1] == 'create-stack']

    def deleted(self) -> list[str]:
        return [self._name(c[c.index('--stack-name') + 1]) for c in self.calls if c[1] == 'delete-stack']


def test_stack_names_fit_the_gate_harness_and_tap_namespaces():
    stacks = installer.RunStacks(RUN)
    assert stacks.installs == (f'honua-gate-{RUN}', f'honua-gate-{RUN}3')
    assert stacks.tap == f'honua-gate-{RUN}-tap'


def test_bound_template_puts_the_workload_boundary_on_every_role(tmp_path):
    config = _config(tmp_path)
    out = tmp_path / 'bound.json'
    assert installer.bind_gate_template(config.harness_dir / installer.TEMPLATE_PATH, 'boundary-arn', out) == 2
    bound = json.loads(out.read_text())
    assert {r['Properties']['PermissionsBoundary'] for r in bound['Resources'].values()
            if r['Type'] == 'AWS::IAM::Role'} == {'boundary-arn'}
    assert 'PermissionsBoundary' not in json.dumps(bound['Resources']['OpsTopic'])


def test_bound_template_deletes_its_trail_with_the_gate_stack(tmp_path):
    config = _config(tmp_path)
    out = tmp_path / 'bound.json'
    installer.bind_gate_template(config.harness_dir / installer.TEMPLATE_PATH, 'boundary-arn', out)
    trail = json.loads(out.read_text())['Resources']['ProtectionTrail']
    assert (trail['DeletionPolicy'], trail['UpdateReplacePolicy']) == ('Delete', 'Delete')


def test_install_publishes_then_creates_two_default_installs_and_the_tap(tmp_path):
    aws = FakeAws()
    published = []
    config = _config(tmp_path)
    result = installer.install(config, aws, publish=published.append)
    assert published == [config]
    assert aws.created() == [f'honua-gate-{RUN}', f'honua-gate-{RUN}3', f'honua-gate-{RUN}-tap']
    install_call = next(c for c in aws.calls if c[1] == 'create-stack')
    params = install_call[install_call.index('--parameters') + 1:]
    assert not any('WatchdogMode' in item or 'Protection' in item for item in params)
    assert f'ParameterKey=ServerImageUri,ParameterValue={IMAGE}' in params
    assert 'Key=HonuaGate,Value=true' in install_call and 'Key=honua:qualification,Value=true' in install_call
    assert install_call[install_call.index('--template-url') + 1] == (
        f'https://honua-gate-templates-{ACCOUNT}.s3.us-east-1.amazonaws.com/templates/qualification-{RUN}/deploy.yaml')
    tap = json.loads((config.journal_dir / 'tap.json').read_text())
    topics = tap['Resources']['TapPolicy']['Properties']['PolicyDocument']['Statement'][0]['Condition']
    assert len(topics['ArnEquals']['aws:SourceArn']) == 2
    assert tap['Resources']['Tap']['Properties']['QueueName'] == f'honua-gate-{RUN}-tap'
    assert result['tapQueueUrl'] == f'https://sqs/honua-gate-{RUN}-tap' and result['runId'] == RUN


def test_a_failed_install_stops_and_teardown_deletes_what_was_started(tmp_path):
    aws = FakeAws()
    aws.fail_create.add(f'honua-gate-{RUN}')
    config = _config(tmp_path)
    with pytest.raises(ObservationError, match='did not reach CREATE_COMPLETE'):
        installer.install(config, aws, publish=lambda _c: None)
    assert f'honua-gate-{RUN}-tap' not in aws.created()
    results = installer.teardown(config, aws)
    assert results == {f'honua-gate-{RUN}-tap': {'stackStatus': 'NOT_STARTED'}, f'honua-gate-{RUN}': NOTHING_LEFT,
                       f'honua-gate-{RUN}3': NOTHING_LEFT}


def test_teardown_lowers_protection_only_on_installs_and_deletes_one_named_stack(tmp_path):
    aws = FakeAws()
    config = _config(tmp_path)
    installer.install(config, aws, publish=lambda _c: None)
    assert installer.teardown(config, aws, only=f'honua-gate-{RUN}-tap') == {f'honua-gate-{RUN}-tap': NOTHING_LEFT}
    assert not [c for c in aws.calls if c[0] == 'prepare-delete']
    assert aws.deleted() == [f'honua-gate-{RUN}-tap']
    installer.teardown(config, aws, only=f'honua-gate-{RUN}')
    assert [c for c in aws.calls if c[0] == 'prepare-delete'] == [('prepare-delete', f'honua-gate-{RUN}')]
    assert aws.deleted() == [f'honua-gate-{RUN}-tap', f'honua-gate-{RUN}']
    with pytest.raises(ObservationError, match='is not a stack of run'):
        installer.teardown(config, aws, only='honua-gate-7')


def _teardown_command(config, out):
    return ['teardown', '--run-id', RUN, '--image', IMAGE, '--harness', str(config.harness_dir),
            '--journal-dir', str(config.journal_dir), '--stack', f'honua-gate-{RUN}', '--out', str(out)]


def test_teardown_writes_and_prints_what_the_stack_left(tmp_path, monkeypatch, capsys):
    aws = FakeAws()
    config = _config(tmp_path)
    installer.install(config, aws, publish=lambda _c: None)
    aws.kept_topics = True
    monkeypatch.setattr(installer, 'AwsCliAdapter', lambda _config: aws)
    out = tmp_path / 'proof/teardown.json'
    assert installer.main(_teardown_command(config, out), ENVIRONMENT) == 0
    assert json.loads(out.read_text()) == {f'honua-gate-{RUN}': {
        'stackStatus': 'DELETE_COMPLETE', 'remainingResources': [
            {'type': 'AWS::SNS::Topic', 'logicalId': 'OpsTopic', 'state': 'kept', 'accepted': True}]}}
    assert f'honua-gate-{RUN}: its template keeps AWS::SNS::Topic OpsTopic (kept)' in capsys.readouterr().out


def test_a_failed_teardown_still_writes_everything_the_stack_left(tmp_path, monkeypatch):
    aws = FakeAws()
    config = _config(tmp_path)
    installer.install(config, aws, publish=lambda _c: None)
    aws.kept_topics = True
    aws.account.buckets = {f'honua-gate-{RUN}-stray': None}
    monkeypatch.setattr(installer, 'AwsCliAdapter', lambda _config: aws)
    out = tmp_path / 'teardown.json'
    assert installer.main(_teardown_command(config, out), ENVIRONMENT) == 1
    result = json.loads(out.read_text())[f'honua-gate-{RUN}']
    assert result['stackStatus'] == 'DELETE_NOT_CONFIRMED'
    assert [(entry['type'], entry['accepted']) for entry in result['remainingResources']] == [
        ('AWS::S3::Bucket', False), ('AWS::SNS::Topic', True)]


def test_teardown_fails_on_what_the_template_does_not_keep_and_on_what_cannot_be_read(tmp_path):
    aws = FakeAws()
    config = _config(tmp_path)
    installer.install(config, aws, publish=lambda _c: None)
    aws.account.buckets = {f'honua-gate-{RUN}-stray': None}
    with pytest.raises(ObservationError, match=f'AWS::S3::Bucket honua-gate-{RUN}-stray'):
        installer.teardown(config, aws, only=f'honua-gate-{RUN}')
    aws.account.errors = {'list-buckets': 'AccessDenied'}
    with pytest.raises(ObservationError, match='could not be read: buckets .*AccessDenied'):
        installer.teardown(config, aws, only=f'honua-gate-{RUN}3')


def test_teardown_never_touches_a_stack_another_run_owns(tmp_path):
    aws = FakeAws()
    config = _config(tmp_path)
    installer.install(config, aws, publish=lambda _c: None)
    aws.stacks[f'honua-gate-{RUN}3']['Tags'] = [{'Key': 'HonuaGate', 'Value': 'true'}]
    with pytest.raises(ObservationError, match='Teardown incomplete'):
        installer.teardown(config, aws, only=f'honua-gate-{RUN}3')
    assert f'honua-gate-{RUN}3' not in aws.deleted()


def test_publish_runs_the_harness_publisher_with_a_bound_private_qualification_copy(tmp_path):
    config = _config(tmp_path)
    config.journal_dir.mkdir(parents=True)
    seen = {}

    def run(command, **kwargs):
        seen['command'] = command
        return subprocess.CompletedProcess(command, 0, 'launch url with account', '')

    installer.publish_template(config, run=run)
    command = seen['command']
    assert command[command.index('--version') + 1] == f'qualification-{RUN}'
    assert '--qualification-faults' in command and '--private-bucket' in command
    bound = json.loads(Path(command[command.index('--template') + 1]).read_text())
    assert bound['Resources']['TaskRole']['Properties']['PermissionsBoundary'] == (
        f'arn:aws:iam::{ACCOUNT}:policy/HonuaGateWorkloadBoundary')
    with pytest.raises(ObservationError, match='exit code 2'):
        installer.publish_template(config, run=lambda c, **k: subprocess.CompletedProcess(c, 2, '', 'denied'))


@pytest.mark.parametrize('field,value,pattern', [
    ('run_id', 'abc', 'run_id'), ('admin_email', 'nobody', 'HONUA_GATE_ADMIN_EMAIL'),
    ('image', 'ghcr.io/honua-io/honua-server:latest', 'pinned by digest'), ('cfn_role_arn', '', 'IAM role ARN'),
])
def test_invalid_install_inputs_fail_before_any_aws_call(tmp_path, field, value, pattern):
    aws = FakeAws()
    with pytest.raises(ObservationError, match=pattern):
        installer.install(_config(tmp_path, **{field: value}), aws, publish=lambda _c: None)
    assert aws.calls == []


def test_install_parameters_name_only_inputs_the_current_template_declares(tmp_path):
    keys = [param.split(',', 1)[0].removeprefix('ParameterKey=')
            for param in installer.install_parameters(_config(tmp_path))]
    assert keys == ['NamePrefix', 'ServerImageUri', 'AdminEmail']


def test_publish_command_writes_the_published_template_url_without_installing(tmp_path, monkeypatch):
    config = _config(tmp_path)
    published = []
    monkeypatch.setattr(installer, 'publish_template', published.append)
    out = tmp_path / 'template-url'
    code = installer.main(['publish', '--run-id', RUN, '--image', IMAGE, '--harness', str(config.harness_dir),
                           '--journal-dir', str(config.journal_dir), '--out', str(out)],
                          env={'HONUA_GATE_CFN_ROLE_ARN': CFN_ROLE})
    assert code == 0 and len(published) == 1
    assert out.read_text().strip() == config.template_url


def test_publish_passes_the_console_bundle_and_versions_each_attempt(tmp_path):
    bundle = tmp_path / 'honua-console-0.0.0-trunk.aaaaaaaaaaaa.zip'
    config = _config(tmp_path, attempt='2', console_bundle=bundle)
    config.journal_dir.mkdir(parents=True)
    seen = {}

    def run(command, **kwargs):
        seen['command'] = command
        return subprocess.CompletedProcess(command, 0, '', '')

    installer.publish_template(config, run=run)
    command = seen['command']
    assert command[command.index('--console-bundle') + 1] == str(bundle)
    assert command[command.index('--version') + 1] == f'qualification-{RUN}-2'
    assert config.template_url.endswith(f'/templates/qualification-{RUN}-2/deploy.yaml')
    with pytest.raises(ObservationError, match='attempt'):
        installer.validate_config(_config(tmp_path, attempt='x'))


def test_a_failed_create_names_the_first_failed_resources_without_account_details():
    def aws(*command):
        if command[:2] == ('cloudformation', 'wait'):
            raise AwsCommandError('aws cloudformation wait failed')
        assert command[:2] == ('cloudformation', 'describe-stack-events')
        return {'StackEvents': [
            {'LogicalResourceId': 'Stack', 'ResourceStatus': 'ROLLBACK_IN_PROGRESS', 'ResourceStatusReason': 'x'},
            {'LogicalResourceId': 'Service', 'ResourceStatus': 'CREATE_FAILED', 'ResourceStatusReason': 'cancelled'},
            {'LogicalResourceId': 'TaskRole', 'ResourceStatus': 'CREATE_FAILED',
             'ResourceStatusReason': f'not authorized on arn:aws:iam::{ACCOUNT}:role/x'},
        ]}

    with pytest.raises(ObservationError) as raised:
        installer._wait_created(aws, 'stack-id', f'honua-gate-{RUN}')
    message = str(raised.value)
    assert message.index('TaskRole: not authorized') < message.index('Service: cancelled')
    assert ACCOUNT not in message and 'arn:aws' not in message
