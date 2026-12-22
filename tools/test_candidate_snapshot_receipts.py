"""Every promise producer of this repository can test and report a candidate whose manifest is not the checkout's."""
import functools
import json
from pathlib import Path
import shutil

import pytest
import yaml

import image_row_receipt as rows
import mint_nightly_lock
import promise_dispatch
import release_promise_v2 as promise
import workflow_artifacts as artifacts
from test_image_row_receipt import AMD64, ARM64, CANDIDATE, CONTRACT_ROWS, INDEX, SHA, passing

ADOPT = './.github/actions/candidate-input'
RECEIPT_ACTION = './.github/actions/kept-gate-receipt'
CHECKOUT = 'actions/checkout@'
RELEASE_WORKFLOWS = sorted(promise_dispatch.promotion_workflows())
# gate-journey.yml reads a manifest only when it judges the train's receipts, never on an installed stack.
CALLED = {Path(job['uses']).name for job in artifacts.load(artifacts.WORKFLOWS / 'candidate-round.yml')['jobs'].values()
          if 'uses' in job} - {'gate-journey.yml'}


@pytest.fixture(scope='module')
def snapshot(tmp_path_factory):
    """The checkout's inputs as the nightly stamps them for its next label, and the lock they derive."""
    directory = tmp_path_factory.mktemp('snapshot')
    for name in ('platform-manifest.yaml', 'compatibility-matrix.yaml'):
        shutil.copy(artifacts.ROOT / name, directory / name)
    manifest = directory / 'platform-manifest.yaml'
    mint_nightly_lock.stamp_release_label(manifest, '2026.1-rc.97')
    candidate_id = promise_dispatch.qualification_lock_digest(manifest)
    lock = rows._candidate_lock(manifest, None, candidate_id)
    return manifest, promise.Candidate.from_lock(lock), json.loads(lock)


def _results_for(gate, candidate, server_image):
    """A passing run's result files and tested digests, naming this candidate instead of the fixture's."""
    evidence = passing(gate)
    renamed = {SHA: candidate.server_sha, INDEX: server_image['digest'], CANDIDATE.id: candidate.id,
               AMD64: server_image['platformDigests']['amd64'], ARM64: server_image['platformDigests']['arm64']}
    text = json.dumps([evidence.results, evidence.tested])
    for old, new in renamed.items():
        text = text.replace(old, new)
    results, tested = json.loads(text)
    if 'clients' in results:
        versions = candidate.identities['sdkVersions']
        cells = results['clients']['results']
        present = {cell['package'] for cell in cells}
        cells += [{'package': name, 'status': 'pass'} for name in versions if name not in present and '://' not in name]
        for cell in cells:
            cell['version'] = versions[cell['package']]
    return results, tested


@pytest.mark.parametrize('gate', sorted(rows.PRODUCERS))
def test_an_image_row_is_reported_for_a_lock_the_checkout_does_not_derive(gate, snapshot, tmp_path):
    manifest, candidate, lock = snapshot
    server_image = next(item for item in lock['components']['honua-server']['artifacts'] if item['kind'] == 'image')
    documents = {item['coordinate']: item['sha256'] for component in lock['components'].values()
                 for item in component['artifacts'] if item['kind'] == 'spec'}
    registries = rows.Registries(
        platforms=lambda *_: server_image['platformDigests'],
        revisions=lambda *_: dict.fromkeys(rows.SCANNED_ARCHITECTURES, candidate.server_sha),
        packages=lambda pinned: {pin['package']: pin['version'] for pin in pinned['clientArtifacts'].values()},
        document_sha256=documents.get)
    results, tested = _results_for(gate, candidate, server_image)
    argv = ['--gate', gate, '--candidate-id', candidate.id, '--out', str(tmp_path / 'receipts')]
    for name, document in results.items():
        (tmp_path / f'{name}.json').write_text(json.dumps(document))
        argv += ['--result', f'{name}={tmp_path / name}.json']
    for architecture, digest in tested.items():
        argv += ['--tested', f'{architecture}={digest}']
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rows, 'Evidence', functools.partial(rows.Evidence, registries=registries))
        assert rows.main([*argv, '--manifest', str(artifacts.ROOT / 'platform-manifest.yaml')]) == 1
        assert not (tmp_path / 'receipts').exists()
        assert rows.main([*argv, '--manifest', str(manifest)]) == 0
    row = rows.PRODUCERS[gate].row
    receipt = json.loads((tmp_path / f'receipts/{row}.json').read_text())
    assert promise.receipt_problem(receipt, CONTRACT_ROWS[row], candidate) is None


@pytest.mark.parametrize('workflow', RELEASE_WORKFLOWS)
def test_a_dispatch_can_name_the_candidate_snapshot(workflow):
    declared = artifacts.triggers(artifacts.load(artifacts.WORKFLOWS / workflow))['workflow_dispatch']['inputs']
    assert declared['candidate_ref'].get('required') is False and declared['candidate_ref']['default'] == ''


def _reads_the_manifest(step):
    return (step.get('uses') == RECEIPT_ACTION or 'platform-manifest.yaml' in step.get('run', '')
            or 'image_row_receipt.py' in step.get('run', ''))


@pytest.mark.parametrize('workflow', sorted({*RELEASE_WORKFLOWS, *CALLED, 'dispatch-promise-producers.yml'}))
def test_every_job_adopts_the_snapshot_before_it_reads_the_manifest(workflow):
    for name, job in artifacts.load(artifacts.WORKFLOWS / workflow)['jobs'].items():
        steps = job.get('steps', [])
        readers = [position for position, step in enumerate(steps) if _reads_the_manifest(step)]
        if not readers:
            continue
        adopted = [position for position, step in enumerate(steps) if step.get('uses') == ADOPT]
        assert len(adopted) == 1 and adopted[0] < readers[0], (workflow, name)
        assert steps[adopted[0]]['if'] == '${{ inputs.candidate_ref }}', (workflow, name)
        assert steps[adopted[0]]['with'] == {'candidate_ref': '${{ inputs.candidate_ref }}'}, (workflow, name)
        own_checkouts = [position for position, step in enumerate(steps) if str(step.get('uses')).startswith(CHECKOUT)
                         and 'repository' not in (step.get('with') or {})]
        assert own_checkouts and max(own_checkouts) < adopted[0], (workflow, name)


@pytest.mark.parametrize('workflow', RELEASE_WORKFLOWS)
def test_a_called_workflow_that_takes_a_snapshot_is_given_the_callers(workflow):
    for name, job in artifacts.load(artifacts.WORKFLOWS / workflow)['jobs'].items():
        if not str(job.get('uses') or '').startswith('./'):
            continue
        declared = artifacts.triggers(artifacts.load(artifacts.ROOT / job['uses']))['workflow_call'] or {}
        if 'candidate_ref' in declared.get('inputs', {}):
            assert job['with'].get('candidate_ref') == '${{ inputs.candidate_ref }}', (workflow, name)


def test_the_nightly_proof_producers_test_the_snapshot_whose_lock_they_are_given():
    jobs = artifacts.load(artifacts.WORKFLOWS / 'nightly-certification.yml')['jobs']
    for job in ('launch_stack_qualification', 'cloud_qualification'):
        step, = [item for item in jobs[job]['steps'] if 'dispatch-cloud-proof' in item.get('run', '')]
        assert step['run'].count('dispatch-cloud-proof') == step['run'].count('--candidate-ref "$CANDIDATE_REF"') == 1
        assert step['env']['CANDIDATE_REF'] == '${{ needs.protocol_ledger.outputs.candidate_ref }}'
