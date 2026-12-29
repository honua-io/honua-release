"""The scheduled AOT evidence run proves trunk's pin first, then hands that proof to both gates."""
from pathlib import Path

import pytest
import yaml

import aot_gate_evidence as evidence

ROOT = Path(__file__).resolve().parents[1]
PROOF_RUN = 100
AMD64, ARM64 = 'sha256:' + '1' * 64, 'sha256:' + '2' * 64
CANDIDATE = {'server_sha': 'a' * 40, 'server_digest': 'sha256:' + 'b' * 64,
             'platform_lock_digest': 'sha256:' + 'c' * 64}


class FakeApi:
    def __init__(self, failing=()):
        self.failing, self.dispatched = failing, []

    def __call__(self, method, path, body=None):
        if method == 'POST':
            workflow = path.split('/workflows/')[1].split('/')[0]
            self.dispatched.append((workflow, body))
            return {'workflow_run_id': PROOF_RUN + len(self.dispatched) - 1}
        run_id = int(path.rsplit('/', 1)[1])
        workflow = self.dispatched[run_id - PROOF_RUN][0]
        return {'id': run_id, 'status': 'completed', 'event': 'workflow_dispatch', 'head_branch': 'trunk',
                'path': f'.github/workflows/{workflow}',
                'conclusion': 'failure' if workflow in self.failing else 'success'}


@pytest.fixture
def manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, 'candidate_inputs', lambda _: dict(CANDIDATE))
    path = tmp_path / 'platform-manifest.yaml'
    path.write_text(yaml.safe_dump(
        {'components': {'honua-server': {'platformDigests': {'amd64': AMD64, 'arm64': ARM64}}}}))
    return path


def test_both_gates_receive_the_proof_of_the_pinned_image(manifest):
    api = FakeApi()
    evidence.refresh(api, manifest)
    (proof, sent), *gates = api.dispatched
    assert proof == evidence.PROOF.name
    assert sent['inputs'] == {**CANDIDATE, 'amd64_digest': AMD64, 'arm64_digest': ARM64}
    assert {workflow for workflow, _ in gates} == set(evidence.PROOF_ARTIFACTS)
    for _, body in gates:
        assert body['ref'] == evidence.TRUNK
        assert body['inputs'].items() >= {**CANDIDATE, 'source_run_id': str(PROOF_RUN)}.items()


def test_a_failed_proof_dispatches_no_gate(manifest):
    api = FakeApi(failing={evidence.PROOF.name})
    with pytest.raises(LookupError, match=evidence.PROOF.name):
        evidence.refresh(api, manifest)
    assert len(api.dispatched) == 1


@pytest.mark.parametrize('status', sorted(evidence.REFUSED))
def test_a_token_without_dispatch_rights_is_named_in_the_error(manifest, status):
    def refuse(method, path, body=None):
        raise evidence.receipts.ApiError(status, 'Not Found')
    with pytest.raises(PermissionError, match='RELEASE_GH_TOKEN could not start honua-io/honua-server'):
        evidence.refresh(refuse, manifest)


def test_a_failed_gate_fails_the_run_after_both_gates_ran(manifest):
    api = FakeApi(failing={'gate-rc2-aot-regression.yml'})
    with pytest.raises(LookupError, match='gate-rc2-aot-regression.yml'):
        evidence.refresh(api, manifest)
    assert len(api.dispatched) == 3


@pytest.mark.parametrize('gate', sorted(evidence.PROOF_ARTIFACTS))
def test_the_gate_accepts_every_input_it_is_sent(gate):
    document = yaml.safe_load((ROOT / '.github/workflows' / gate).read_text())
    declared = document.get('on', document.get(True))['workflow_dispatch']['inputs']
    sent = {*CANDIDATE, 'source_run_id', 'artifact_name', 'proof_file'}
    assert sent <= declared.keys()
    assert {name for name, spec in declared.items() if spec.get('required')} <= sent
