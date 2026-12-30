"""The release promise names the jobs whose failures count. A job left out, or named wrongly, is a failure that nobody sees."""
from __future__ import annotations

import dataclasses

import pytest

import other_testers as others
from producer_history import Producer, Reader
import release_promise_v2 as promise
import tester_scan as scan
from test_other_testers import OTHER_SOURCE, SOURCE, GitHub, github, job, run, verdict  # noqa: F401
from test_release_promise_v2 import CANDIDATE, CONTRACT

SERVER = 'honua-io/honua-server'
IMAGE_BUILD, DEV_IMAGE = 'nightly-container-build.yml', 'dev-image.yml'
COMPOSE = 'Publish Compose executor and customer quickstart'
LAMBDA = 'Build & Push Lambda AOT'
REAL_COMMIT = '4b5ae4f18805e24e0d6c09eace1f87bade7fa128'
REAL_RUN = run(52538069811, f'Nightly Container Build · refs/tags/nightly-candidate-{REAL_COMMIT[:7]}', run_number=1, head_sha=REAL_COMMIT,
               head_branch=f'nightly-candidate-{REAL_COMMIT[:7]}', repository={'full_name': SERVER}, created_at='2026-12-29T14:09:58Z',
               run_started_at='2026-12-29T14:09:58Z', updated_at='2026-12-29T16:09:58Z')
REAL_JOBS = {
    'success': ['Select certified trunk candidate', 'Mirror .NET base images (MCR -> GHCR)', 'Build & Push AOT (arm64)', 'Build & Push AOT (amd64)',
                'Build & Push JIT (arm64-full)', 'Build & Push JIT (arm64)', 'Build & Push JIT (amd64-full)', 'Build & Push JIT (amd64)',
                'Publish AOT Manifests', 'Candidate AOT image certification tests', 'Require nightly image evidence'],
    'failure': [f'{LAMBDA} (amd64)', f'{LAMBDA} (arm64)', 'Publish JIT Manifests-full', 'Publish JIT Manifests', COMPOSE],
    'skipped': ['Publish Lambda AOT Manifests']}


def _failed(github: GitHub, workflow: str, candidate: promise.Candidate, row_id: str = 'supply') -> list[dict]:  # noqa: F811
    row = next(row for row in CONTRACT['rows'] if row['id'] == row_id)['producer']
    reader = Reader(github.read, None)
    return [found for name in row['workflows'] for tester in others.testers_of(Producer(row_id, row['repo'], name), row['alsoTestedBy'])
            if tester.runs.workflow == workflow for found in others.failures(tester, reader, candidate)['runs']]


@pytest.mark.parametrize('repaired', [(), (LAMBDA,), (COMPOSE,), (COMPOSE, LAMBDA)])
def test_the_real_nightly_whose_compose_images_had_open_findings_is_red(github, repaired):  # noqa: F811
    github.runs[IMAGE_BUILD] = [REAL_RUN]
    github.jobs[REAL_RUN['id']] = [job(name, 'success' if name.startswith(repaired or 'no job') else conclusion)
                                   for conclusion, names in REAL_JOBS.items() for name in names]
    failed = _failed(github, IMAGE_BUILD, dataclasses.replace(CANDIDATE, server_sha=REAL_COMMIT))
    assert [found['id'] for found in failed] == ([] if len(repaired) == 2 else [REAL_RUN['id']])


@pytest.mark.parametrize(('changes', 'named', 'red'), [
    ({'event': 'schedule', 'head_sha': OTHER_SOURCE}, '', True), ({'event': 'schedule', 'head_sha': OTHER_SOURCE}, f' source {SOURCE}', True),
    ({'event': 'schedule', 'head_sha': SOURCE}, f' source {OTHER_SOURCE}', False), ({'event': 'workflow_dispatch'}, '', True)])
def test_a_dev_image_counts_for_the_commit_its_jobs_name_and_not_for_the_commit_it_ran_at(github, changes, named, red):  # noqa: F811
    github.runs[DEV_IMAGE] = [run(1, 'Dev image', repository={'full_name': SERVER}, **changes)]
    github.jobs[1] = [job(f'Build & Push dev AOT (amd64){named}', 'failure')]
    assert bool(_failed(github, DEV_IMAGE, CANDIDATE)) is red
    github.jobs[1] = [job(f'Build & Push dev AOT (amd64){named}', 'success'), job('Notify the dev stack updater', 'failure')]
    assert _failed(github, DEV_IMAGE, CANDIDATE) == []


def test_a_tag_build_that_failed_fails_the_supply_row(github, monkeypatch):  # noqa: F811
    github.runs['deploy.yml'] = [run(1, 'Build & Publish Images', event='push', head_sha=SOURCE, repository={'full_name': SERVER})]
    github.jobs[1] = [job('Build & Push honua-server (amd64)', 'failure')]
    assert verdict(github, monkeypatch, 'supply')['status'] == 'FAIL'


@pytest.mark.parametrize('value', [False, 'yes', None])
def test_server_in_jobs_can_only_be_true(value):
    assert not promise._is_tester({'repo': SERVER, 'workflow': DEV_IMAGE, 'serverInJobs': value})


FILE = '''on: push
jobs:
  plain: {}
  matrix: {name: "Build ${{ matrix.image }} for ${{ matrix.arch }}"}
  anything: {name: "${{ matrix.name }}"}
  outer: {name: Outer, uses: ./.github/workflows/inner.yml}
'''
SOURCES = {'new.yml': FILE, 'inner.yml': 'on: workflow_call\njobs:\n  test: {name: Inner}\n'}


def _renamed(jobs: list[str], ran: list[str] | None) -> list[str]:
    """What the scan reports for a workflow with this file and this latest run."""
    contract = {'rows': [{'producer': {'alsoTestedBy': {'gate.yml': [{'repo': SERVER, 'workflow': 'new.yml', 'jobs': jobs}]}}}]}

    def read(url: str) -> dict:
        if '/jobs?' in url:
            return {'jobs': [job(name, 'success') for name in ran], 'total_count': len(ran)}
        assert f'/{SERVER}/actions/workflows/new.yml/runs?status=completed' in url
        return {'workflow_runs': [] if ran is None else [{'id': 7}]}
    return scan.renamed_jobs(contract, {SERVER: SOURCES}, read)


@pytest.mark.parametrize('ran', [None, [], ['other']])
def test_a_listed_job_that_neither_the_latest_run_nor_the_file_has_is_red(ran):
    assert _renamed(['plain', 'Build x for y', 'Outer / Inner'], ran) == []
    for gone in ('Plain', 'Build x', 'Outer / test', 'Inner', 'whatever'):
        assert _renamed(['plain', gone], ran) == [f'{SERVER} new.yml: no job is named "{gone}" any more, so its failures do not count']


@pytest.mark.parametrize('ran', ['whatever', 'whatever (amd64)', 'whatever / inner'])
def test_a_job_whose_name_only_a_run_can_tell_is_found_in_the_latest_run(ran):
    assert _renamed(['whatever'], [ran]) == [] and len(_renamed(['whatever'], [f'not {ran}'])) == 1


def test_every_job_listed_for_this_repository_is_in_its_file():
    contract = {'rows': [{'producer': {'alsoTestedBy': {name: [other for other in others_ if other['repo'] == scan.THIS_REPOSITORY]}}}
                         for row in CONTRACT['rows'] for name, others_ in row['producer'].get('alsoTestedBy', {}).items()]}
    assert scan.renamed_jobs(contract, {scan.THIS_REPOSITORY: scan._local_sources()}, lambda url: {'workflow_runs': []}) == []
