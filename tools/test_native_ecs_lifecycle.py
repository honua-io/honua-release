"""Exercise the ECS lifecycle with CloudFormation and ECS fixtures."""
import copy
import json

import pytest

from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError, ReadinessPendingError
from leftover_account_fake import LeftoverAccount
from native_ecs_attempt import StackAttempt, open_attempt
from native_ecs_lifecycle import (
    QualificationRun, ReadinessWait, cleanup_stack, qualify_installation,
    teardown_owned_attempt, verify_installation,
)
from test_launch_stack_observations import DIGEST, IMAGE, STACK, FakeAws

STACK_ID = f'arn:aws:cloudformation:us-east-1:000000000000:stack/{STACK}/00000000-0000-0000-0000-000000000001'
_UNSET = object()
CANDIDATE = {
    'serverImage': IMAGE,
    'imageDigest': IMAGE.split('@')[1],
    'platformDigests': {'amd64': 'sha256:' + 'c' * 64, 'arm64': DIGEST},
}


class LifecycleAws(FakeAws):
    def __init__(self):
        super().__init__()
        self.stack = self.data['describe-stacks']['Stacks'][0]
        self.stack['StackId'] = STACK_ID
        self.delete_count = 0
        self.retained = False
        self.skipped_resources = set()
        self.resource_statuses = {}
        self.drop_deleted_resource = False
        self.describe_failures = 0
        self.wait_interrupted = False
        self.creates = 0
        self.paginate_inventory = False
        self.inventory_continuations = 0
        self.cleanup_template = _UNSET
        self.account = LeftoverAccount()

    def scope(self):
        return '000000000000', 'us-east-1'

    def create_stack(self, attempt, image):
        assert (attempt.stack_name, image) == (STACK, IMAGE)
        self.creates += 1
        self.stack['Tags'].extend(attempt.tags)
        return STACK_ID

    def _delete_status(self, logical_id):
        if logical_id in self.resource_statuses:
            return self.resource_statuses[logical_id]
        if self.retained or logical_id in self.skipped_resources:
            return 'DELETE_SKIPPED'
        return 'DELETE_COMPLETE'

    def _delete_stack(self):
        self.delete_count += 1
        self.stack['StackStatus'] = 'DELETE_COMPLETE'
        for resource in self.data['list-stack-resources']['StackResourceSummaries']:
            resource['ResourceStatus'] = self._delete_status(resource['LogicalResourceId'])
        if self.drop_deleted_resource:
            self.data['list-stack-resources']['StackResourceSummaries'].pop()
        return {}

    def __call__(self, service, operation, *args):
        if self.account.answers(service, operation):
            return self.account(service, operation, *args)
        if operation == 'list-stacks':
            return {'StackSummaries': [{'StackName': STACK, 'StackId': STACK_ID}]}
        if operation == 'list-stack-resources' and self.paginate_inventory:
            resources = self.data[operation]['StackResourceSummaries']
            if args[-2:] == ('--next-token', 'page-2'):
                self.inventory_continuations += 1
                return {'StackResourceSummaries': resources[1:]}
            return {'StackResourceSummaries': resources[:1], 'NextToken': 'page-2'}
        if service == 'cloudformation':
            assert args[-2:] in (('--stack-name', STACK_ID), ('--stack-name', STACK))
        if operation == 'describe-stacks' and self.describe_failures:
            self.describe_failures -= 1
            raise TimeoutError('describe timed out')
        if operation == 'wait':
            if self.wait_interrupted and args[0] == 'stack-create-complete':
                raise KeyboardInterrupt
            self.calls.append((service, operation, args))
            return {}
        if operation == 'delete-stack':
            self.calls.append((service, operation, args))
            return self._delete_stack()
        if operation == 'get-template' and self.delete_count > 0 and self.cleanup_template is not _UNSET:
            self.calls.append((service, operation, args))
            return {'TemplateBody': copy.deepcopy(self.cleanup_template)}
        return super().__call__(service, operation, *args)


@pytest.fixture
def attempt(tmp_path):
    return StackAttempt(tmp_path / 'attempt.json', STACK, '000000000000', 'us-east-1', 'run-12-attempt-1')


def _run(attempt, run_journey=None, readiness_wait=None):
    return QualificationRun(
        attempt=attempt,
        run_journey=run_journey or (lambda _: None),
        readiness_wait=readiness_wait or ReadinessWait(),
    )


def test_returns_matching_platform_and_cleanup_evidence(attempt):
    aws = LifecycleAws()
    result = qualify_installation(aws, CANDIDATE, _run(attempt))
    assert result['stackId'] == STACK_ID
    assert result['installation']['resolvedPlatformImageDigest'] == DIGEST
    assert result['cleanup']['stackStatus'] == 'DELETE_COMPLETE'
    assert result['cleanup']['remainingResources'] == []
    assert aws.delete_count == 1


def test_kept_ready_stack_is_not_deleted(attempt):
    aws = LifecycleAws()
    run = QualificationRun(attempt=attempt, run_journey=lambda _: None, keep_ready_stack=True)
    result = qualify_installation(aws, CANDIDATE, run)
    assert result['stackId'] == STACK_ID
    assert result['cleanup'] is None
    assert aws.delete_count == 0


def test_kept_stack_is_still_deleted_when_its_journey_fails(attempt):
    aws = LifecycleAws()

    def fail_journey(_):
        raise ObservationError('journey failed')

    run = QualificationRun(attempt=attempt, run_journey=fail_journey, keep_ready_stack=True)
    with pytest.raises(ObservationError):
        qualify_installation(aws, CANDIDATE, run)
    assert aws.delete_count == 1


@pytest.mark.parametrize('observed', [DIGEST, CANDIDATE['imageDigest']])
def test_qualify_accepts_child_or_pinned_index_digest(attempt, observed):
    aws = LifecycleAws()
    aws.data['describe-tasks']['tasks'][0]['containers'][0]['imageDigest'] = observed
    result = qualify_installation(aws, CANDIDATE, _run(attempt))
    assert result['installation']['observedPlatformImageDigest'] == observed
    assert result['installation']['resolvedPlatformImageDigest'] == DIGEST
    assert aws.delete_count == 1


@pytest.mark.parametrize('arch,observed,expected', [
    ('X86_64', CANDIDATE['platformDigests']['amd64'], CANDIDATE['platformDigests']['amd64']),
    ('X86_64', CANDIDATE['imageDigest'], CANDIDATE['platformDigests']['amd64']),
    ('ARM64', CANDIDATE['platformDigests']['arm64'], CANDIDATE['platformDigests']['arm64']),
    ('ARM64', CANDIDATE['imageDigest'], CANDIDATE['platformDigests']['arm64']),
])
def test_verify_installation_accepts_child_or_index_digest(arch, observed, expected):
    installation = {'declaredImage': IMAGE, 'cpuArchitecture': arch, 'observedPlatformImageDigest': observed}
    verified = verify_installation(installation, IMAGE, CANDIDATE['platformDigests'])
    assert verified['resolvedPlatformImageDigest'] == expected


@pytest.mark.parametrize('arch,observed', [
    ('X86_64', CANDIDATE['platformDigests']['arm64']),
    ('X86_64', 'sha256:' + 'f' * 64),
    ('ARM64', CANDIDATE['platformDigests']['amd64']),
    ('ARM64', 'sha256:' + 'f' * 64),
])
def test_verify_installation_rejects_wrong_arch_or_unrelated_digest(arch, observed):
    installation = {'declaredImage': IMAGE, 'cpuArchitecture': arch, 'observedPlatformImageDigest': observed}
    with pytest.raises(ObservationError, match='platform digest'):
        verify_installation(installation, IMAGE, CANDIDATE['platformDigests'])


def test_failed_journey_deletes_on_first_attempt_and_keeps_original_error(attempt):
    aws = LifecycleAws()

    def fail_journey(stack_id):
        assert stack_id == STACK_ID
        assert aws.delete_count == 0
        raise RuntimeError('journey failed')

    with pytest.raises(RuntimeError, match='journey failed'):
        qualify_installation(aws, CANDIDATE, _run(attempt, fail_journey))
    assert aws.delete_count == 1
    operations = [call[1] for call in aws.calls]
    assert operations[0] == 'describe-stacks'
    assert operations[operations.index('delete-stack') - 1] == 'list-stack-resources'
    assert 'list-stack-resources' in operations[operations.index('delete-stack') + 1:]


def test_wrong_runtime_digest_skips_journey_and_still_deletes(attempt):
    aws = LifecycleAws()
    candidate = copy.deepcopy(CANDIDATE)
    candidate['platformDigests']['arm64'] = 'sha256:' + 'd' * 64
    with pytest.raises(ObservationError, match='platform digest'):
        qualify_installation(aws, candidate, _run(attempt, lambda _: pytest.fail('journey ran')))
    assert aws.delete_count == 1


class FailedInstallAws(LifecycleAws):
    """An install that failed late and could not roll back: CloudFormation refuses to update it."""

    def __init__(self, blocking=()):
        super().__init__()
        self.blocking = set(blocking)

    def prepare_delete(self, stack_id):
        raise ObservationError('Cannot disable deletion protection while stack is in ROLLBACK_FAILED')

    def __call__(self, service, operation, *args):
        if operation == 'wait' and args[0] == 'stack-create-complete':
            self.stack['StackStatus'] = 'ROLLBACK_FAILED'
            raise AwsCommandError('aws cloudformation wait failed')
        if operation == 'wait' and self.blocking:
            self.stack['StackStatus'] = 'DELETE_FAILED'
            for resource in self.data['list-stack-resources']['StackResourceSummaries']:
                if resource['LogicalResourceId'] in self.blocking:
                    resource['ResourceStatus'] = 'DELETE_FAILED'
            raise AwsCommandError('aws cloudformation wait failed')
        return super().__call__(service, operation, *args)


def test_an_install_that_failed_to_roll_back_is_deleted_without_an_update(attempt):
    aws = FailedInstallAws()
    with pytest.raises(AwsCommandError):
        qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.delete_count == 1 and aws.stack['StackStatus'] == 'DELETE_COMPLETE'


def test_a_failed_update_rollback_still_has_deletion_protection_turned_off_first(attempt):
    aws = FailedInstallAws()
    aws.stack['StackStatus'] = 'UPDATE_ROLLBACK_FAILED'
    with open_attempt(attempt, IMAGE) as owned:
        owned.pin_arn(STACK_ID)
        with pytest.raises(ObservationError, match='Cannot disable deletion protection'):
            cleanup_stack(aws, owned, aws.stack)
    assert aws.delete_count == 0


def test_a_protected_resource_that_blocks_the_deletion_is_named(attempt):
    aws = FailedInstallAws(blocking=['Service'])
    with pytest.raises(ObservationError, match=r'blocked by Service \(AWS::ECS::Service\)'):
        qualify_installation(aws, CANDIDATE, _run(attempt))


def test_a_failed_install_with_termination_protection_is_not_deleted(attempt):
    aws = FailedInstallAws()
    aws.stack['EnableTerminationProtection'] = True
    with pytest.raises(ObservationError, match='termination protection'):
        qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.delete_count == 0


@pytest.mark.parametrize('created_id', [None, STACK_ID[:-1] + '2'])
def test_a_failed_install_this_attempt_did_not_create_is_not_deleted(attempt, created_id):
    aws = FailedInstallAws()
    aws.stack['StackStatus'] = 'ROLLBACK_FAILED'
    with open_attempt(attempt, IMAGE) as owned:
        if created_id:
            owned.pin_arn(created_id)
        with pytest.raises(ObservationError, match='ROLLBACK_FAILED'):
            cleanup_stack(aws, owned, aws.stack)
    assert aws.delete_count == 0


def test_retained_resource_fails_cleanup(attempt):
    aws = LifecycleAws()
    aws.retained = True
    with pytest.raises(ObservationError, match='resource deletion'):
        qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.delete_count == 1


def test_inconsistent_candidate_pin_fails_before_creation(attempt):
    aws = LifecycleAws()
    candidate = {**CANDIDATE, 'imageDigest': DIGEST}
    with pytest.raises(ObservationError, match='candidate image'):
        qualify_installation(aws, candidate, _run(attempt))
    assert not aws.calls
    assert aws.creates == 0


def test_incomplete_terminal_inventory_fails_cleanup(attempt):
    aws = LifecycleAws()
    aws.drop_deleted_resource = True
    with pytest.raises(ObservationError, match='Incomplete resource deletion inventory'):
        qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.delete_count == 1


def test_lost_create_response_recovers_by_name(attempt):
    aws = LifecycleAws()

    def create(identity, image):
        LifecycleAws.create_stack(aws, identity, image)
        raise TimeoutError('create acknowledgement lost')

    aws.create_stack = create
    result = qualify_installation(aws, CANDIDATE, _run(attempt))
    assert result['stackId'] == STACK_ID
    assert aws.creates == aws.delete_count == 1
    assert aws.calls[0][2] == ('--stack-name', STACK)


def test_retries_transient_first_describe(attempt):
    aws = LifecycleAws()
    aws.describe_failures = 1
    qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.delete_count == 1


def test_interrupted_wait_cleans_up_by_arn(attempt):
    aws = LifecycleAws()
    aws.wait_interrupted = True
    with pytest.raises(KeyboardInterrupt):
        qualify_installation(aws, CANDIDATE, _run(attempt, lambda _: pytest.fail('journey ran')))
    assert aws.delete_count == 1


def test_replay_recovers_interrupted_create_without_creating_again(attempt):
    aws = LifecycleAws()

    def create(identity, image):
        LifecycleAws.create_stack(aws, identity, image)
        raise KeyboardInterrupt

    aws.create_stack = create
    with pytest.raises(KeyboardInterrupt):
        qualify_installation(aws, CANDIDATE, _run(attempt, lambda _: pytest.fail('journey ran')))
    with pytest.raises(ObservationError, match='Recovered interrupted attempt'):
        qualify_installation(
            aws, CANDIDATE, _run(attempt, lambda _: pytest.fail('replay certified the old attempt')),
        )
    assert aws.creates == aws.delete_count == 1


def test_foreign_same_name_is_left_untouched(attempt):
    aws = LifecycleAws()

    def create(identity, image):
        LifecycleAws.create_stack(aws, identity, image)
        aws.stack['Tags'] = [tag for tag in aws.stack['Tags'] if tag['Key'] != 'HonuaGateOwner']
        raise TimeoutError('create acknowledgement lost')

    aws.create_stack = create
    with pytest.raises(ObservationError, match='ownership'):
        qualify_installation(aws, CANDIDATE, _run(attempt, lambda _: pytest.fail('journey ran')))
    assert aws.delete_count == 0


def test_replay_requires_original_pre_delete_inventory(attempt):
    aws = LifecycleAws()
    aws.drop_deleted_resource = True
    for _ in range(2):
        with pytest.raises(ObservationError, match='Incomplete resource deletion inventory'):
            qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.creates == aws.delete_count == 1


def test_wrong_effective_scope_fails_before_create(attempt):
    aws = LifecycleAws()
    aws.scope = lambda: ('000000000000', 'us-west-2')
    with pytest.raises(ObservationError, match='effective account or region'):
        qualify_installation(aws, CANDIDATE, _run(attempt, lambda _: pytest.fail('journey ran')))
    assert aws.creates == aws.delete_count == 0


def test_prepared_journal_can_start_create(attempt):
    aws = LifecycleAws()
    with open_attempt(attempt, IMAGE) as prepared:
        token = prepared.token

    def create(owned, image):
        assert owned.token == token
        return LifecycleAws.create_stack(aws, owned, image)

    aws.create_stack = create
    qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.creates == aws.delete_count == 1


def test_retries_describe_during_install_observation(attempt, monkeypatch):
    monkeypatch.setattr('native_ecs_attempt.time.sleep', lambda _: None)

    class TransientInstallRead(LifecycleAws):
        def __call__(self, service, operation, *args):
            result = super().__call__(service, operation, *args)
            if operation == 'wait' and args[0] == 'stack-create-complete':
                self.describe_failures = 1
            return result

    aws = TransientInstallRead()
    qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.creates == aws.delete_count == 1


def test_install_and_cleanup_follow_paginated_resource_inventory(attempt):
    aws = LifecycleAws()
    aws.paginate_inventory = True

    def fail_journey(_):
        raise RuntimeError('journey failed')

    with pytest.raises(RuntimeError, match='journey failed'):
        qualify_installation(aws, CANDIDATE, _run(attempt, fail_journey))
    assert aws.delete_count == 1
    assert aws.inventory_continuations == 4


RETAINED_TEMPLATE_DICT = {
    'Resources': {
        'Cluster': {'Type': 'AWS::ECS::Cluster'}, 'Service': {'Type': 'AWS::ECS::Service'},
        'ServerTask': {'Type': 'AWS::ECS::TaskDefinition', 'DeletionPolicy': 'Delete'},
        'Targets': {'Type': 'AWS::ElasticLoadBalancingV2::TargetGroup'},
        'AuditLogs': {'Type': 'AWS::Logs::LogGroup', 'DeletionPolicy': 'Retain'},
        'ProtectionTrail': {'Type': 'AWS::CloudTrail::Trail', 'DeletionPolicy': 'RetainExceptOnCreate'},
        'Database': {'Type': 'AWS::RDS::DBInstance', 'DeletionPolicy': 'Snapshot'},
    },
}

RETAINED_TEMPLATE_YAML = (
    "Description: |\n  Resources:\n    Service:\n      DeletionPolicy: Retain\n"
    "Resources:\n"
    "  Cluster:\n    Type: AWS::ECS::Cluster\n    Metadata:\n"
    "      note: 'don''t\n    DeletionPolicy: Retain\n    keep'\n"
    "  Service:\n    Type: AWS::ECS::Service\n    Metadata:\n"
    "      note: \"hello\n    DeletionPolicy: Retain\n    world\"\n"
    "    Properties:\n      Cluster: !Ref Cluster\n      Code:\n"
    "        ZipFile: !Sub |\n          DeletionPolicy: Retain\n      Nested:\n        DeletionPolicy: Retain\n"
    "  ServerTask:\n    Type: AWS::ECS::TaskDefinition\n    DeletionPolicy: Delete\n"
    "  Targets:\n    Type: AWS::ElasticLoadBalancingV2::TargetGroup\n    Metadata: {\n    DeletionPolicy: Retain\n    }\n"
    "  AuditLogs:\n    Type: AWS::Logs::LogGroup\n    DeletionPolicy: 'Retain' # audit\n"
    "  ProtectionTrail:\n    Type: AWS::CloudTrail::Trail\n    DeletionPolicy: RetainExceptOnCreate\n"
    "  Database:\n    Type: AWS::RDS::DBInstance\n    DeletionPolicy: Snapshot\n"
    "Outputs:\n  StackId:\n    Value: !Ref AWS::StackId\n"
)
RETAINED_TEMPLATE_FLOW_YAML = (
    "Resources:\n"
    "  AuditLogs: {Type: AWS::Logs::LogGroup, DeletionPolicy: Retain}\n"
    "  ProtectionTrail: {Type: AWS::CloudTrail::Trail, DeletionPolicy: RetainExceptOnCreate}\n"
    "  Database: {Type: AWS::RDS::DBInstance, DeletionPolicy: Snapshot}\n"
)
EXTRA_RESOURCES = (
    ('AuditLogs', 'AWS::Logs::LogGroup', 'audit-logs'),
    ('ProtectionTrail', 'AWS::CloudTrail::Trail', 'protection-trail'),
    ('Database', 'AWS::RDS::DBInstance', 'db-1'),
)


def _aws_with_extra_resources(template_body):
    aws = LifecycleAws()
    aws.data['list-stack-resources']['StackResourceSummaries'].extend([
        {'LogicalResourceId': logical, 'ResourceType': kind, 'PhysicalResourceId': physical}
        for logical, kind, physical in EXTRA_RESOURCES
    ])
    aws.cleanup_template = template_body
    return aws


def test_prepare_delete_removals_before_inventory_succeed_cleanup(attempt):
    aws = LifecycleAws()
    removed_ids = {'ProtectionRuntimeEndpoint', 'VpcFlowLog'}
    aws.data['list-stack-resources']['StackResourceSummaries'].extend([
        {'LogicalResourceId': 'ProtectionRuntimeEndpoint', 'ResourceType': 'AWS::EC2::VPCEndpoint',
         'PhysicalResourceId': 'vpce-1'},
        {'LogicalResourceId': 'VpcFlowLog', 'ResourceType': 'AWS::EC2::FlowLog', 'PhysicalResourceId': 'fl-1'},
    ])

    def prepare_delete(stack_id):
        assert stack_id == STACK_ID
        aws.calls.append(('cloudformation', 'update-stack', ('--stack-name', stack_id)))
        summaries = aws.data['list-stack-resources']['StackResourceSummaries']
        aws.data['list-stack-resources']['StackResourceSummaries'] = [
            item for item in summaries if item['LogicalResourceId'] not in removed_ids
        ]

    aws.prepare_delete = prepare_delete
    result = qualify_installation(aws, CANDIDATE, _run(attempt))
    assert result['cleanup']['stackStatus'] == 'DELETE_COMPLETE' and result['cleanup']['remainingResources'] == []
    operations = [call[1] for call in aws.calls]
    assert operations[operations.index('update-stack') + 1] == 'list-stack-resources'
    assert operations[operations.index('delete-stack') - 1] == 'list-stack-resources'


@pytest.mark.parametrize('template_body', [
    RETAINED_TEMPLATE_DICT, json.dumps(RETAINED_TEMPLATE_DICT),
    RETAINED_TEMPLATE_YAML, RETAINED_TEMPLATE_FLOW_YAML,
])
def test_template_retained_delete_skipped_resources_succeed_cleanup(attempt, template_body):
    aws = _aws_with_extra_resources(template_body)
    aws.skipped_resources = {'AuditLogs', 'ProtectionTrail'}
    aws.account.log_groups = {'audit-logs': 1_797_760_800_000}
    aws.account.add_snapshot('final', 'db-1', '2026-12-20T10:00:00+00:00')
    result = qualify_installation(aws, CANDIDATE, _run(attempt))
    assert result['cleanup']['stackStatus'] == 'DELETE_COMPLETE'
    assert result['cleanup']['remainingResources'] == [
        {'type': 'AWS::CloudTrail::Trail', 'logicalId': 'ProtectionTrail', 'state': 'kept', 'accepted': True},
        {'type': 'AWS::Logs::LogGroup', 'logicalId': 'AuditLogs', 'state': 'kept', 'accepted': True},
        {'type': 'AWS::RDS::DBSnapshot', 'logicalId': 'Database', 'name': 'final', 'state': 'kept', 'accepted': True}]
    assert aws.delete_count == 1


@pytest.mark.parametrize('template_body,skipped', [
    (RETAINED_TEMPLATE_DICT, {'AuditLogs', 'Service'}),
    (RETAINED_TEMPLATE_DICT, {'Database'}), (RETAINED_TEMPLATE_DICT, {'ServerTask'}),
    (RETAINED_TEMPLATE_YAML, {'Cluster'}), (RETAINED_TEMPLATE_YAML, {'Service'}),
    (RETAINED_TEMPLATE_YAML, {'Targets'}), (RETAINED_TEMPLATE_YAML, {'Database'}),
])
def test_non_retained_delete_skipped_resource_fails_cleanup(attempt, template_body, skipped):
    aws = _aws_with_extra_resources(template_body)
    aws.skipped_resources = skipped
    with pytest.raises(ObservationError, match='Stack resource deletion was not confirmed'):
        qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.delete_count == 1


def test_cleanup_fails_when_what_is_left_cannot_be_read(attempt):
    aws = LifecycleAws()
    aws.account.errors = {'list-buckets': 'AccessDenied'}
    with pytest.raises(ObservationError, match=r'could not be read: buckets .*AccessDenied'):
        qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.delete_count == 1


def test_retained_resource_with_delete_failed_status_fails_cleanup(attempt):
    aws = _aws_with_extra_resources(RETAINED_TEMPLATE_DICT)
    aws.resource_statuses = {'AuditLogs': 'DELETE_FAILED'}
    with pytest.raises(ObservationError, match='Stack resource deletion was not confirmed'):
        qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.delete_count == 1


@pytest.mark.parametrize('bad_template', [
    None, '', '{invalid-json', {}, 'Outputs: {}\n', 'Resources:\n  Service:\n    Metadata: "unclosed\n',
])
def test_invalid_template_fails_cleanup_when_delete_skipped(attempt, bad_template):
    aws = LifecycleAws()
    aws.cleanup_template = bad_template
    aws.skipped_resources = {'Service'}
    with pytest.raises(ObservationError, match='could not be read: .*template is unreadable'):
        qualify_installation(aws, CANDIDATE, _run(attempt))
    assert aws.delete_count == 1


class _TransientReadinessAws(LifecycleAws):
    def __init__(self, fault):
        super().__init__()
        self.fault = fault
        self.alarm_reads = 0

    def __call__(self, service, operation, *args):
        result = super().__call__(service, operation, *args)
        if operation == 'describe-alarms':
            self.alarm_reads += 1
        if self.alarm_reads != 1:
            return result
        if operation == 'describe-alarms' and self.fault == 'alarm':
            result['MetricAlarms'][0]['StateValue'] = 'ALARM'
        if operation == 'get-metric-statistics' and '--metric-name' in args:
            metric = args[args.index('--metric-name') + 1]
            self._mutate_metric(metric, result)
        return result

    def _mutate_metric(self, metric, result):
        if metric == 'HealthyHostCount' and self.fault == 'missing-telemetry':
            result['Datapoints'] = []
        elif metric == 'HealthyHostCount' and self.fault == 'stale-timestamp':
            result['Datapoints'][0]['Timestamp'] = '2026-11-29T05:54:00Z'
        elif metric == 'HealthyHostCount' and self.fault == 'min-zero':
            result['Datapoints'][0]['Minimum'] = 0.0
        elif metric == 'UnHealthyHostCount' and self.fault == 'unhealthy':
            result['Datapoints'][0]['Maximum'] = 1.0


@pytest.mark.parametrize('fault', ['alarm', 'missing-telemetry', 'stale-timestamp', 'min-zero', 'unhealthy'])
def test_retries_transient_readiness_convergence_until_ready(attempt, fault):
    aws = _TransientReadinessAws(fault)
    sleeps = []
    wait = ReadinessWait(attempts=3, poll_seconds=15.0, sleep=sleeps.append)
    result = qualify_installation(aws, CANDIDATE, _run(attempt, readiness_wait=wait))
    assert result['stackId'] == STACK_ID
    assert aws.alarm_reads == 2
    assert sleeps == [15.0]
    assert aws.delete_count == 1


def test_persistent_readiness_alarm_exhausts_wait_and_deletes(attempt):
    aws = LifecycleAws()
    aws.data['describe-alarms']['MetricAlarms'][0]['StateValue'] = 'ALARM'
    sleeps = []
    wait = ReadinessWait(attempts=3, poll_seconds=12.0, sleep=sleeps.append)
    with pytest.raises(ReadinessPendingError, match='ALARM state'):
        qualify_installation(aws, CANDIDATE, _run(attempt, lambda _: pytest.fail('journey ran'), wait))
    assert sum(op == 'describe-alarms' for _, op, _ in aws.calls) == 3
    assert sleeps == [12.0, 12.0]
    assert aws.delete_count == 1


@pytest.mark.parametrize('fault', ['wrong-dimensions', 'missing-binding', 'invalid-state', 'wrong-digest'])
def test_structural_mismatch_fails_immediately_with_zero_retries(attempt, fault):
    aws = LifecycleAws()
    if fault == 'wrong-dimensions':
        aws.data['describe-alarms']['MetricAlarms'][0]['Dimensions'][1]['Value'] = 'other-targets'
    elif fault == 'missing-binding':
        aws.data['list-stack-resources']['StackResourceSummaries'] = [
            r for r in aws.data['list-stack-resources']['StackResourceSummaries']
            if r['LogicalResourceId'] != 'OpsAlarmNoHealthyTargets'
        ]
    elif fault == 'invalid-state':
        aws.data['describe-alarms']['MetricAlarms'][0]['StateValue'] = 'UNKNOWN'
    else:
        aws.data['describe-tasks']['tasks'][0]['containers'][0]['imageDigest'] = ''
    sleeps = []
    wait = ReadinessWait(attempts=5, poll_seconds=15.0, sleep=sleeps.append)
    with pytest.raises(ObservationError) as exc_info:
        qualify_installation(aws, CANDIDATE, _run(attempt, lambda _: pytest.fail('journey ran'), wait))
    assert not isinstance(exc_info.value, ReadinessPendingError)
    assert sleeps == []
    assert sum(op == 'describe-alarms' for _, op, _ in aws.calls) <= 1
    assert aws.delete_count == 1


@pytest.mark.parametrize('wait', [ReadinessWait(attempts=0), ReadinessWait(poll_seconds=-1.0)])
def test_invalid_readiness_wait_fails_before_stack_create(attempt, wait):
    aws = LifecycleAws()
    with pytest.raises(ObservationError, match='Readiness wait'):
        qualify_installation(aws, CANDIDATE, _run(attempt, readiness_wait=wait))
    assert aws.creates == 0 and not aws.calls


def test_observe_installed_callback_supports_zero_task_stacks_with_shared_cleanup(attempt):
    aws = LifecycleAws()
    observed = []
    run = QualificationRun(
        attempt=attempt, run_journey=lambda sid: observed.append(('journey', sid)),
        observe_installed=lambda sid: (observed.append(('observe', sid)) or {'declaredImage': IMAGE, 'completedAt': '2026-12-28T00:00:00Z'}),
    )
    result = qualify_installation(aws, CANDIDATE, run)
    assert observed == [('observe', STACK_ID), ('journey', STACK_ID)]
    assert result['installedAt'] == '2026-12-28T00:00:00Z' and aws.delete_count == 1
    assert not any(op == 'list-tasks' for _, op, _ in aws.calls)


def test_teardown_owned_attempt_returns_not_created_when_stack_never_landed(attempt):
    class MissingStackAws(LifecycleAws):
        def __call__(self, service, operation, *args):
            if operation == 'describe-stacks':
                raise AwsCommandError('missing', error_code='ValidationError')
            return super().__call__(service, operation, *args)

    with open_attempt(attempt, IMAGE) as owned:
        owned.begin_create()
        assert teardown_owned_attempt(MissingStackAws(), owned) == {'stackStatus': 'NOT_CREATED'}
