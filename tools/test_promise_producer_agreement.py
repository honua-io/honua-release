"""The release promise contract and the workflows it names agree on rows, run names, artifacts and result files."""
from pathlib import Path
import re

import pytest

import image_row_receipt as rows
import promise_dispatch
import release_promise_v2 as promise
import workflow_artifacts as artifacts
import workflow_expressions as expressions
from test_image_row_receipt import passing

LOCK_DIGEST = 'sha256:' + 'c' * 64
ACTION = './.github/actions/kept-gate-receipt'
BUILT = [row for row in promise.load_contract()['rows'] if row['producer'].get('state') == 'built']
OWN = {f'{row["id"]}': row['producer']['workflows'] for row in BUILT if row['producer'].get('repo') == promise_dispatch.REPO}
GATES = sorted(rows.PRODUCERS)


def steps(gate):
    jobs = artifacts.load(artifacts.WORKFLOWS / f'{gate}.yml')['jobs'].values()
    return [step for job in jobs for step in job.get('steps', [])]


def emitting_step(gate):
    """The one step that writes this gate's v2 receipt, directly or through the shared action."""
    found = [step for step in steps(gate)
             if f'image_row_receipt.py --gate {gate} ' in step.get('run', '')
             or (step.get('uses') == ACTION and step['with']['gate'] == gate and step['with'].get('results'))]
    assert len(found) == 1, gate
    return found[0]


def handed_over(gate):
    """The result names a workflow passes to the receipt writer."""
    step = emitting_step(gate)
    if 'run' in step:
        return set(re.findall(r'--result "?([\w-]+)=', step['run']))
    return {line.split('=', 1)[0].strip() for line in step['with']['results'].splitlines() if line.strip()}


def test_every_built_row_has_exactly_the_contract_producers():
    emitted = {}
    for gate, producer in rows.PRODUCERS.items():
        emitted.setdefault(producer.row, set()).add(f'{gate}.yml')
    assert emitted == {row: set(workflows) for row, workflows in OWN.items()}


def test_the_rows_another_repository_produces_are_exactly_these():
    assert {row['id']: row['producer']['repo'] for row in BUILT
            if row['producer'].get('repo') not in (None, promise_dispatch.REPO)} == {
        'full-ci': 'honua-io/honua-server', 'cite': 'honua-io/honua-server'}


@pytest.mark.parametrize('gate', GATES)
def test_the_run_name_carries_the_candidate_id(gate):
    workflow = artifacts.load(artifacts.WORKFLOWS / f'{gate}.yml')
    declared = artifacts.triggers(workflow)['workflow_dispatch']['inputs']
    values = artifacts.called_inputs(declared, {'platform_lock_digest': LOCK_DIGEST}, {})
    assert LOCK_DIGEST in expressions.render(workflow['run-name'], values)


@pytest.mark.parametrize('gate', GATES)
def test_a_candidate_run_uploads_one_contract_artifact(gate):
    workflow = artifacts.WORKFLOWS / f'{gate}.yml'
    declared = artifacts.triggers(artifacts.load(workflow))['workflow_dispatch']['inputs']
    values = artifacts.called_inputs(declared, {'platform_lock_digest': LOCK_DIGEST}, {})
    names = [upload.name for upload in artifacts.run_uploads(workflow, values)]
    assert names.count('release-promise-receipts') == 1


@pytest.mark.parametrize('gate', GATES)
def test_the_receipt_is_written_to_the_root_of_the_uploaded_directory(gate):
    step = emitting_step(gate)
    if 'run' not in step:
        step, = [item for item in artifacts.load(artifacts.ROOT / ACTION / 'action.yml')['runs']['steps']
                 if 'image_row_receipt.py' in item.get('run', '')]
        assert step['run'].count('--out "$RUNNER_TEMP/release-promise-receipts"') == 2
        return
    upload, = [item['with'] for item in steps(gate) if (item.get('with') or {}).get('name') == 'release-promise-receipts']
    assert '--out receipts' in step['run'] and upload['path'].rstrip('/') == 'receipts'


@pytest.mark.parametrize('gate', GATES)
def test_the_workflow_hands_over_the_results_the_receipt_reads(gate):
    assert handed_over(gate) == set(passing(gate).results)


def test_the_agent_gate_still_uploads_the_compliance_receipt_beside_the_row():
    run = emitting_step('gate-agent-safety')['run']
    assert 'cp security-agent-default-deny.json receipts/' in run


@pytest.mark.parametrize('gate', GATES)
def test_the_daily_dispatcher_accounts_for_the_producer(gate):
    assert f'{gate}.yml' in promise_dispatch.DISPATCHED.keys() | promise_dispatch.EXCLUDED.keys()


@pytest.mark.parametrize('gate', ['gate-rc2-aot-regression', 'gate-rc2-aot-soak'])
def test_the_aot_gates_read_proof_only_from_the_server_producer(gate):
    workflow = artifacts.load(artifacts.WORKFLOWS / f'{gate}.yml')
    fetch, = [step['run'] for step in steps(gate) if 'fetch_verified_evidence.py' in step.get('run', '')]
    assert 'source_repo' not in artifacts.triggers(workflow)['workflow_dispatch']['inputs']
    assert '--repo honua-io/honua-server' in fetch and '--workflow rc2-rigor-producers.yml' in fetch
