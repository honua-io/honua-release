"""Every field of the Launch Stack proof follows the stack, the image or the run it reports."""
from __future__ import annotations

import copy

import pytest

import run_launch_stack_qualification as driver
from report_fields import fields, moved_fields
from test_run_launch_stack_qualification import (
    AMD64_DIGEST, FINAL_SNAPSHOT, FakeQualificationAws, _config, _deps, _keep_final_snapshot, _measurement,
)

OTHER_SHA = '9' * 40
OTHER_DIGEST = 'sha256:' + '9' * 64
RUN_CHANGES = {'server_sha': (OTHER_SHA, 'serverSha'), 'platform_lock_digest': (OTHER_DIGEST, 'platformLockDigest')}
# The run ends without a proof when one of these is not as stated, so a proof can hold only this value.
REFUSED_OTHERWISE = {'orchestrator', 'redis', 'defaultImage', 'protectionProfile', 'publishedAotImage',
                     'imageSizeMethod', 'cleanup.stackStatus'}
# Other tests compare these two with the run's own image and stack.
NAMED_BY_THE_RUN = {'imageDigest', 'stackName'}


def qualify(directory, aws=None, deps=None, **config):
    aws = aws or FakeQualificationAws()
    return driver.run_qualification(_config(directory, **config), _deps(aws, **(deps or {})))


@pytest.fixture
def proof(tmp_path):
    return qualify(tmp_path / 'before')


def moved(before, after):
    return moved_fields(before, after) - {'observedAt'}


@pytest.mark.parametrize(('name', 'value', 'field'), [(name, *change) for name, change in RUN_CHANGES.items()])
def test_the_proof_follows_the_run_it_belongs_to(tmp_path, proof, name, value, field):
    assert moved(proof, qualify(tmp_path / 'after', **{name: value})) == {field}


def test_the_proof_gives_the_size_of_the_image_the_stack_runs(tmp_path, proof):
    larger = _measurement(platform_sizes={'amd64': 250_000_000, 'arm64': 270_000_000})
    after = qualify(tmp_path / 'after', deps={'inspect_image': lambda _config: larger})
    assert moved(proof, after) == {'imageSizeBytes'} and after['imageSizeBytes'] == 270_000_000


def test_the_proof_names_the_architecture_and_the_image_the_stack_runs(tmp_path, proof):
    aws = FakeQualificationAws()
    parameters = aws.data['describe-stacks']['Stacks'][0]['Parameters']
    next(item for item in parameters if item['ParameterKey'] == 'CpuArchitecture')['ParameterValue'] = 'X86_64'
    aws.data['describe-tasks']['tasks'][0]['containers'][0]['imageDigest'] = AMD64_DIGEST
    after = qualify(tmp_path / 'after', aws)
    assert moved(proof, after) == {'cpuArchitecture', 'resolvedPlatformImageDigest', 'imageSizeBytes'}
    assert (after['cpuArchitecture'], after['resolvedPlatformImageDigest']) == ('X86_64', AMD64_DIGEST)


def test_the_proof_counts_the_healthy_tasks_of_the_stack(tmp_path, proof):
    aws = FakeQualificationAws()
    second = copy.deepcopy(aws.data['describe-tasks']['tasks'][0])
    second['taskArn'] = 'task-2'
    second['containers'][0]['networkInterfaces'][0]['privateIpv4Address'] = '10.0.0.8'
    aws.data['describe-tasks']['tasks'].append(second)
    aws.data['list-tasks']['taskArns'].append('task-2')
    aws.data['describe-services']['services'][0].update(desiredCount=2, runningCount=2)
    aws.data['get-metric-statistics']['HealthyHostCount']['Datapoints'][0].update(Minimum=2.0, Maximum=2.0)
    after = qualify(tmp_path / 'after', aws)
    assert moved(proof, after) == {'healthyTaskCount'} and after['healthyTaskCount'] == 2


def test_the_proof_gives_the_time_the_install_took(tmp_path, proof):
    ticks = iter([0.0, 600.0])
    after = qualify(tmp_path / 'after', deps={'clock': lambda: next(ticks)})
    assert moved(proof, after) == {'installConsoleMinutes'} and after['installConsoleMinutes'] == 10


def test_the_proof_lists_what_the_deleted_stack_left(tmp_path, proof):
    aws = FakeQualificationAws()
    _keep_final_snapshot(aws)
    after = qualify(tmp_path / 'after', aws)
    assert moved(proof, after) == {'cleanup.remainingResources'}
    assert after['cleanup']['remainingResources'] == [FINAL_SNAPSHOT]


def test_no_proof_field_is_without_a_test_that_moves_it(proof):
    follows = {field for _, field in RUN_CHANGES.values()} | {
        'imageSizeBytes', 'cpuArchitecture', 'resolvedPlatformImageDigest', 'healthyTaskCount',
        'installConsoleMinutes', 'cleanup.remainingResources', 'observedAt'}
    assert fields(proof).keys() - follows - REFUSED_OTHERWISE - NAMED_BY_THE_RUN == set()
