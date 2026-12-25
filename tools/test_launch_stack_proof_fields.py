"""Every field of the Launch Stack proof follows the stack, the image or the run it reports."""
from __future__ import annotations

import copy
import datetime as dt

import pytest

import candidate_lock_fake as candidate_lock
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
# The round-trip test compares the stack with the run's own, and its verifier compares the image.
NAMED_BY_THE_RUN = {'imageDigest', 'stackName'}


def qualify(directory, aws=None, deps=None, **config):
    aws = aws or FakeQualificationAws()
    return driver.run_qualification(_config(directory, **config), _deps(aws, **(deps or {})))


@pytest.fixture
def proof(tmp_path):
    return qualify(tmp_path / 'before')


@pytest.fixture
def package(tmp_path):
    directory = tmp_path / 'package'
    candidate_lock.write_package(directory, FakeQualificationAws().data['get-template']['TemplateBody'])
    return directory


def moved(before, after):
    return moved_fields(before, after) - {'observedAt'}


@pytest.mark.parametrize(('name', 'value', 'field'), [(name, *change) for name, change in RUN_CHANGES.items()])
def test_the_proof_follows_the_run_it_belongs_to(tmp_path, proof, name, value, field):
    assert moved(proof, qualify(tmp_path / 'after', **{name: value})) == {field}


def test_the_proof_names_the_package_the_stack_was_created_from(tmp_path, package):
    installed = {'qualification_package': package, 'installer_sha': candidate_lock.INSTALLER_SHA}
    before = qualify(tmp_path / 'before', **installed)
    assert before['installerSha'] == candidate_lock.INSTALLER_SHA
    assert moved(before, qualify(tmp_path / 'other-sha', **{**installed, 'installer_sha': OTHER_SHA})) == {'installerSha'}
    template = package / 'deploy.yaml'
    template.write_bytes(template.read_bytes() + b'\n')
    assert moved(before, qualify(tmp_path / 'other-bytes', **installed)) == {'qualificationTemplateSha256'}


@pytest.mark.parametrize('kept', [False, True])
def test_the_proof_gives_the_time_it_was_made(tmp_path, kept):
    made = dt.datetime(2027, 1, 5, tzinfo=dt.timezone.utc)
    after = qualify(tmp_path, deps={'utc_now': lambda: made}, keep_stack=kept)
    assert after['observedAt'] == '2027-01-05T00:00:00Z'


def test_the_install_facts_of_a_kept_stack_give_its_own_address(tmp_path):
    aws = FakeQualificationAws()
    outputs = aws.data['describe-stacks']['Stacks'][0]['Outputs']
    next(item for item in outputs if item['OutputKey'] == 'HonuaUrl')['OutputValue'] = 'https://other.example.test'
    before = qualify(tmp_path / 'before', keep_stack=True)
    after = qualify(tmp_path / 'after', aws, keep_stack=True)
    assert moved(before, after) == {'stackUrl'} and after['stackUrl'] == 'https://other.example.test'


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


def test_no_proof_field_is_without_a_test_that_moves_it(tmp_path, package):
    installed = {'qualification_package': package, 'installer_sha': candidate_lock.INSTALLER_SHA}
    deleted = qualify(tmp_path / 'deleted', **installed)
    kept = qualify(tmp_path / 'kept', keep_stack=True, **installed)
    follows = {field for _, field in RUN_CHANGES.values()} | {
        'imageSizeBytes', 'cpuArchitecture', 'resolvedPlatformImageDigest', 'healthyTaskCount',
        'installConsoleMinutes', 'cleanup.remainingResources', 'observedAt', 'installerSha',
        'qualificationTemplateSha256', 'stackUrl'}
    assert fields({**deleted, **kept}).keys() - follows - REFUSED_OTHERWISE - NAMED_BY_THE_RUN == set()
