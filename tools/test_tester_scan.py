"""A workflow that can test a server is found, whatever way it reaches the server."""
from __future__ import annotations

import base64
import copy

import pytest

import release_promise_v2 as promise
import tester_scan as scan

CONTRACT = promise.load_contract()
SERVER = 'honua-io/honua-server'
DISPATCHED = 'on:\n  workflow_dispatch:\n    inputs:\n      {name}: {{type: string}}\njobs: {{}}\n'
CALLS = 'on: push\njobs:\n  test:\n    uses: ./.github/workflows/inner.yml\n'


def unnamed(sources: dict, contract: dict = CONTRACT, repository: str = SERVER) -> list[str]:
    return scan.unnamed_testers(contract, {repository: sources})


@pytest.mark.parametrize('name', ['server_image', 'server_digest', 'server_sha', 'candidate_image', 'candidate_ref', 'platform_lock_digest',
                                  'image_ref', 'existing_image', 'expected_image_digest', 'server-image', 'serverImage', 'SERVER_IMAGE',
                                  'Candidate-Source-Commit', 'image-tag', 'platform-lock', 'server_tag', 'server-version', 'candidate-tag',
                                  'serverimage', 'CANDIDATEVERSION'])
def test_a_workflow_that_takes_a_server_or_a_candidate_is_found(name):
    assert unnamed({'new.yml': DISPATCHED.format(name=name)}) == [f'{SERVER} new.yml: takes the input {name}']


@pytest.mark.parametrize(('step', 'sign'), [
    ('uses: aquasecurity/trivy-action@v1', 'scans an image'), ('run: docker pull ghcr.io/honua-io/honua-server@sha256:1', 'names the server image'),
    ('uses: ./.github/workflows/cite-wfs20.yml', 'runs a CITE suite'), ('run: scripts/run_CITE.sh', 'runs a CITE suite'),
    ('run: docker run team-engine', 'runs a CITE suite'), ('run: docker run TeamEngine', 'runs a CITE suite'), ('run: Grype image', 'scans an image'),
    ('run: docker-scout cves', 'scans an image'), ('run: docker pull GHCR.io/Honua-io/Honua-Server', 'names the server image'),
    ('run: docker pull mirror/honua-io/honua-server:2026.1', 'names the server image'),
    ('run: docker pull ghcr.io/${{ github.repository_owner }}/honua-server', 'names the server image'),
    ('env: {IMAGE_NAME: honua-io/honua-server}', 'names the server image'),
    ('uses: honua-io/honua-server/.github/actions/sdk-conformance@v1', 'uses an action of honua-server')])
def test_a_workflow_that_reaches_a_server_inline_is_found(step, sign):
    assert unnamed({'new.yml': f'on: push\njobs:\n  test:\n    steps:\n      - {step}\n'}) == [f'{SERVER} new.yml: {sign}']


@pytest.mark.parametrize('name', ['HONUA_SERVER_IMAGE', 'server-image', 'candidateDigest', 'SERVER_AOT_DIGEST', 'PLATFORM_LOCK'])
@pytest.mark.parametrize('source', [
    'env: {{{name}: x}}\njobs: {{}}\n', 'jobs:\n  test:\n    env: {{{name}: x}}\n', 'jobs:\n  test:\n    steps:\n      - env: {{{name}: x}}\n',
    'jobs:\n  test:\n    steps:\n      - with: {{{name}: x}}\n'], ids=['workflow', 'job', 'step', 'parameter'])
def test_a_server_named_in_a_variable_or_a_parameter_is_found(name, source):
    assert unnamed({'new.yml': 'on: push\n' + source.format(name=name)}) == [f'{SERVER} new.yml: sets {name}']


@pytest.mark.parametrize('name', ['HONUA_SERVER_TEST_FILTER', 'geoserver_image_count', 'MSBUILD_SERVER', 'excited', 'serverless_image_count', 'serverless_tag'])
def test_a_name_that_only_resembles_one_is_not_found(name):
    assert unnamed({'new.yml': f'on: push\nenv: {{{name}: x}}\njobs: {{}}\n'}) == []


def test_a_workflow_is_found_through_the_one_it_calls_which_is_not_reported_itself():
    inner = 'on:\n  workflow_call:\n    inputs:\n      server_image: {type: string}\njobs: {}\n'
    assert unnamed({'outer.yml': CALLS, 'inner.yml': inner}) == [f'{SERVER} outer.yml: takes the input server_image']
    assert unnamed({'outer.yml': CALLS, 'inner.yml': CALLS}) == []


def test_a_workflow_that_reaches_no_server_is_not_found():
    assert unnamed({'docs.yml': 'on: [push]\njobs: {}\n', 'lint.yml': DISPATCHED.format(name='branch')}) == []


def test_a_named_workflow_is_not_found_and_the_same_name_elsewhere_is():
    source = {'rc2-rigor-producers.yml': DISPATCHED.format(name='server_image')}
    assert unnamed(source) == [] and len(unnamed(source, repository='honua-io/honua-sdk-js')) == 1
    contract = copy.deepcopy(CONTRACT)
    contract['notTesters'] = [{'repo': SERVER, 'workflow': 'new.yml', 'reason': 'it builds the image and tests nothing'}]
    assert unnamed({'new.yml': source['rc2-rigor-producers.yml']}, contract) == [] and promise.contract_problems(contract) == []


@pytest.mark.parametrize('listed', [None, {}, [{'repo': SERVER, 'workflow': 'new.yml'}], [{'repo': SERVER, 'workflow': 'new.yml', 'reason': ' '}]])
def test_an_exception_needs_a_reason(listed):
    assert any('notTesters' in problem for problem in promise.contract_problems(CONTRACT | {'notTesters': listed}))


def test_the_scan_of_this_repository_finds_inline_work_that_no_gate_does():
    contract = copy.deepcopy(CONTRACT)
    for row in contract['rows']:
        row['producer'].pop('alsoTestedBy', None)
    assert any(found.startswith(f'{scan.THIS_REPOSITORY} release-bundle.yml: ')
               for found in scan.unnamed_testers(contract, {scan.THIS_REPOSITORY: scan._local_sources()}))


def test_the_workflows_of_another_repository_are_read_and_an_empty_answer_is_refused():
    listed = [{'name': 'a.yml', 'url': 'a'}, {'name': 'README.md', 'url': 'b'}]
    answers = {'a': {'content': base64.b64encode(b'on: push\n').decode()}}
    assert scan.remote_sources(SERVER, lambda url: answers.get(url, listed)) == {'a.yml': 'on: push\n'}
    answers['a']['content'] = base64.b64encode(b'on: push\nenv: {IMAGE_NAME: "${{ github.repository }}"}\njobs: {}\n').decode()
    found = scan.remote_sources(SERVER, lambda url: answers.get(url, listed))
    assert unnamed(found) == [f'{SERVER} a.yml: names the server image']
    with pytest.raises(ValueError, match='lists no workflow'):
        scan.remote_sources(SERVER, lambda url: [])


def test_the_command_fails_while_a_listed_job_is_gone(monkeypatch, capsys):
    monkeypatch.setenv('GH_TOKEN', 'token')
    monkeypatch.setattr(scan, 'unnamed_testers', lambda *_: [])
    monkeypatch.setattr(scan, 'remote_sources', lambda repository, read: {})
    monkeypatch.setattr(scan, 'renamed_jobs', lambda *_: ['the job is gone'])
    assert scan.main() == 1 and 'the job is gone' in capsys.readouterr().out


@pytest.mark.parametrize(('source', 'code'), [('on: push\njobs: {}\n', 0), (DISPATCHED.format(name='server_image'), 1)])
def test_the_command_fails_while_one_tester_is_not_named(monkeypatch, capsys, source, code):
    monkeypatch.setenv('GH_TOKEN', 'token')
    monkeypatch.setattr(scan, '_local_sources', lambda: {'here.yml': 'on: push\njobs: {}\n'})
    monkeypatch.setattr(scan, 'remote_sources', lambda repository, read: {'new.yml': source})
    monkeypatch.setattr(scan, 'renamed_jobs', lambda *_: [])
    assert scan.main() == code and f'{len(scan.OTHER_REPOSITORIES) * code} of 5 workflows' in capsys.readouterr().out
