"""Gate stacks are found with the calls the gate lane role is allowed, and the fake role refuses the others."""
from __future__ import annotations

import pytest

import gate_stacks
from gate_lane_role_fake import STACK_NAME_TAG, allows, as_gate_lane
from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError

STACK_ARN = 'arn:aws:cloudformation:us-east-1:000000000000:stack/{}/1'


@pytest.mark.parametrize('command', [
    ('cloudformation', 'describe-stacks'),
    ('cloudformation', 'describe-stacks', '--stack-name', 'customer'),
    ('cloudformation', 'delete-stack', '--stack-name', STACK_ARN.format('customer')),
    ('cloudformation', 'create-stack', '--stack-name', 'honua-gate-7'),
    ('rds', 'describe-db-snapshots', '--snapshot-type', 'manual'),
    ('rds', 'describe-db-snapshots', '--db-instance-identifier', 'customer-db'),
    ('secretsmanager', 'get-secret-value', '--secret-id', 'honua-gate/idp/client'),
    ('s3api', 'list-objects-v2', '--bucket', 'customer'),
])
def test_the_lane_role_is_refused_what_no_gate_name_scopes(command):
    with pytest.raises(AwsCommandError) as refused:
        as_gate_lane(lambda *_: {})(*command)
    assert refused.value.error_code == 'AccessDenied'


@pytest.mark.parametrize('command', [
    ('cloudformation', 'list-stacks'),
    ('cloudformation', 'describe-stacks', '--stack-name', 'honua-gate-7'),
    ('cloudformation', 'describe-stacks', '--stack-name', STACK_ARN.format('honua-gate-7')),
    ('rds', 'describe-db-snapshots', '--snapshot-type', 'manual', '--db-instance-identifier', 'honua-gate-7-db'),
    ('logs', 'describe-log-groups', '--log-group-name-prefix', '/honua/honua-gate-7/'),
])
def test_the_lane_role_reads_gate_resources_by_name(command):
    assert allows(command)


@pytest.mark.parametrize('command', [
    ('s3api', 'list-buckets'),
    ('resourcegroupstaggingapi', 'get-resources', '--resource-type-filters', 's3'),
    ('secretsmanager', 'describe-secret', '--secret-id', 'generated-name'),
    ('kms', 'describe-key', '--key-id', 'generated-id'),
])
def test_the_lane_role_reads_the_metadata_of_resources_without_a_gate_name(command):
    assert allows(command)


@pytest.mark.parametrize('tags', [
    [], [{'Key': STACK_NAME_TAG, 'Value': 'honua-gate-7'}], [{'Key': 'Team', 'Value': 'customer'}]])
def test_the_lane_role_describes_a_secret_of_a_gate_stack_or_of_no_stack(tags):
    secret = {'ARN': 'generated-name', 'Tags': tags}
    assert as_gate_lane(lambda *_: secret)('secretsmanager', 'describe-secret', '--secret-id', 'generated-name') == secret


def test_only_secrets_are_refused_for_the_stack_that_tags_them():
    answer = {'Tags': [{'Key': STACK_NAME_TAG, 'Value': 'customer'}]}
    assert as_gate_lane(lambda *_: answer)('kms', 'describe-key', '--key-id', 'generated-id') == answer


def test_the_lane_role_is_refused_the_secret_of_another_stack():
    account = as_gate_lane(lambda *_: {'Tags': [{'Key': STACK_NAME_TAG, 'Value': 'customer'}]})
    with pytest.raises(AwsCommandError) as refused:
        account('secretsmanager', 'describe-secret', '--secret-id', 'generated-name')
    assert refused.value.error_code == 'AccessDenied'


def test_every_live_gate_stack_is_found_on_every_page():
    pages = {
        None: {'NextToken': 'more', 'StackSummaries': [
            {'StackName': 'honua-gate-7', 'StackStatus': 'DELETE_COMPLETE'},
            {'StackName': 'customer', 'StackStatus': 'CREATE_COMPLETE'}]},
        'more': {'StackSummaries': [
            {'StackName': 'honua-gate-example-review', 'StackStatus': 'UPDATE_FAILED'}]}}

    def aws(*command):
        return pages[command[command.index('--next-token') + 1] if '--next-token' in command else None]

    assert gate_stacks.live_gate_stack_names(as_gate_lane(aws)) == {'honua-gate-example-review'}


@pytest.mark.parametrize('answer', [{}, {'StackSummaries': None}, []])
def test_an_answer_without_a_stack_list_is_not_an_account_without_stacks(answer):
    with pytest.raises(ObservationError, match='list-stacks returned no StackSummaries'):
        gate_stacks.listed_stacks(lambda *_: answer)


def test_a_listing_that_repeats_a_page_is_refused():
    with pytest.raises(ObservationError, match='list-stacks repeated a page'):
        gate_stacks.listed_stacks(lambda *_: {'StackSummaries': [], 'NextToken': 'same'})
