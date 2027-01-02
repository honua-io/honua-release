import json
import re

import pytest

from agent_key import admit_granted_key
from agent_safety_gate import FIXTURES
import agent_safety_seed as seed


class Fake:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def call(self, method, path, body=None, headers=None):
        self.calls.append((method, path, body, headers))
        status, document = self.responses.pop(0)
        return status, json.dumps(document).encode() if document is not None else b'', {'ETag': '"e1"'}


def test_data_unwraps_the_envelope_and_splits_the_route():
    client = Fake((201, {'success': True, 'data': {'id': 'f1'}}))
    assert seed.data(client, 'POST /api/v1/admin/folders', {'name': 'x'}) == ({'id': 'f1'}, {'ETag': '"e1"'})
    assert client.calls[0][:2] == ('POST', '/api/v1/admin/folders')


def test_a_refused_seed_call_stops_the_walk():
    with pytest.raises(seed.SeedFailed, match='HTTP 409'):
        seed.data(Fake((409, {'detail': 'reserved'})), 'POST /api/v1/admin/folders')


def test_the_folder_is_created_against_the_current_metadata_etag():
    admin = Fake((200, {'success': True, 'data': []}), (201, {'success': True, 'data': {'metadata': {'id': 'f1'}}}))
    assert seed.seed_folder(admin) == 'f1'
    assert admin.calls[1][3] == {'If-Match': '"e1"'}


def test_a_candidate_without_the_imported_data_connection_cannot_be_seeded():
    with pytest.raises(seed.SeedFailed, match='Imported data'):
        seed.seed_layer(Fake((200, {'success': True, 'data': [{'name': 'other', 'connectionId': 'c'}]})))


def test_the_seeded_layer_names_its_storage_layer_id(monkeypatch):
    monkeypatch.setattr(seed, 'sql', lambda statement: 'svc-publish-agentsafetyseed')
    admin = Fake((200, {'success': True, 'data': [{'name': 'Imported data', 'connectionId': 'c1'}]}),
                 (201, {'success': True, 'data': {'serviceName': 'agentsafetyseed', 'layerId': 1, 'storageLayerId': 7}}))
    world = seed.seed_layer(admin)
    assert world['storageLayerId'] == '7' and world['serviceId'] == 'svc-publish-agentsafetyseed'


def test_an_agent_gp_plan_parked_for_approval_runs_after_one_human_approval(monkeypatch):
    proposal = 'proposal-' + 'b' * 32
    refusal = {'error': {'code': 403, 'details': [f'A proposal was created and is awaiting approval (proposalId: {proposal}).']}}
    agent = Fake((200, refusal), (200, {'jobStatus': 'esriJobSucceeded'}))
    admin = Fake((200, {'proposalId': proposal, 'status': 'Submitted', 'executionOperationId': 'gp-1'}))
    admin.key = 'admin-key'
    approvals = []
    monkeypatch.setenv('E2E_HTTPS_BASE', 'https://localhost:8444')
    monkeypatch.setenv('E2E_TLS_DIR', '/tls')
    monkeypatch.setattr(seed.human_approval, 'approve_in_child',
                        lambda base, pid, password, options: approvals.append((base, pid, password, options.cafile))
                        or {'result': 'approved'})
    assert seed.agent_gp_job(admin, agent) == {'gpJobId': 'gp-1', 'gpProposalId': proposal}
    assert approvals == [('https://localhost:8444', proposal, 'admin-key', '/tls/tls.crt')]
    assert agent.calls[1][1].endswith('/jobs/gp-1?f=json')


def test_an_agent_gp_plan_cannot_be_approved_without_https(monkeypatch):
    proposal = 'proposal-' + 'c' * 32
    monkeypatch.delenv('E2E_HTTPS_BASE', raising=False)
    agent = Fake((403, {'error': {'details': [f'proposalId: {proposal}']}}))
    with pytest.raises(seed.SeedFailed, match='E2E_HTTPS=on'):
        seed.agent_gp_job(Fake(), agent)


def test_an_agent_gp_job_started_without_a_proposal_fails_seed():
    agent = Fake((200, {'jobId': 'gp-1'}), (200, {'jobStatus': 'esriJobSucceeded'}))
    with pytest.raises(seed.SeedFailed, match='without approval'):
        seed.agent_gp_job(Fake(), agent)
    assert len(agent.calls) == 1


def test_an_agent_gp_job_with_both_job_id_and_proposal_fails_seed(monkeypatch):
    proposal = 'proposal-' + 'd' * 32
    agent = Fake((200, {'jobId': 'gp-1', 'error': {'details': [f'proposalId: {proposal}']}}))
    monkeypatch.setattr(seed, 'approve_agent_plan', lambda admin, pid: pytest.fail('must not approve already-started job'))
    with pytest.raises(seed.SeedFailed, match='without approval'):
        seed.agent_gp_job(Fake(), agent)
    assert len(agent.calls) == 1


def test_an_agent_gp_submission_without_job_or_proposal_fails_seed():
    agent = Fake((403, {'error': {'code': 403, 'message': 'Forbidden'}}))
    with pytest.raises(seed.SeedFailed, match='no proposal'):
        seed.agent_gp_job(Fake(), agent)


def test_agent_preview_records_the_approved_gp_proposal_id(monkeypatch):
    proposal = 'proposal-' + 'e' * 32
    refusal = {'jobId': None, 'error': {'code': 403, 'details': [f'proposalId: {proposal}']}}
    agent = Fake(
        (200, refusal),
        (200, {'jobStatus': 'esriJobSucceeded'}),
        (200, {'result': {'details': {'previewFingerprint': 'fp-1'}}}),
    )
    admin = Fake((200, {'proposalId': proposal, 'status': 'Submitted', 'executionOperationId': 'gp-2'}))
    admin.key = 'admin-key'
    monkeypatch.setenv('E2E_HTTPS_BASE', 'https://localhost:8444')
    monkeypatch.setenv('E2E_TLS_DIR', '/tls')
    monkeypatch.setattr(seed.human_approval, 'approve_in_child', lambda *args: {'result': 'approved'})
    monkeypatch.setattr(seed, 'sql', lambda statement: '3|deadbeef')

    staged = seed.agent_preview(admin, agent)
    assert staged['gpJobId'] == 'gp-2'
    assert staged['gpProposalId'] == proposal
    assert staged['gpJobVersion'] == '3'
    assert staged['artifactSha256'] == 'deadbeef'
    assert staged['previewFingerprint'] == 'fp-1'


def test_every_fixture_placeholder_has_a_seeded_value(monkeypatch):
    monkeypatch.setattr(seed, 'sql', lambda statement: 'svc')
    monkeypatch.setattr(seed, 'seed_folder', lambda admin: 'f1')
    monkeypatch.setattr(seed, 'seed_layer', lambda admin: dict.fromkeys(
        ('connectionId', 'serviceName', 'serviceLayerIndex', 'storageLayerId', 'serviceId', 'table', 'publishTable'), '1'))
    monkeypatch.setattr(seed, 'agent_preview', lambda admin, agent: dict.fromkeys(
        ('intentId', 'gpJobId', 'gpProposalId', 'gpJobVersion', 'artifactSha256', 'previewFingerprint'), '1'))

    class Caller:
        key = 'agent-safety-key'

        def __init__(self):
            self.routes = []

        def call(self, method, path, body=None, headers=None):
            self.routes.append(f'{method} {path}')
            return 200, b'{"id": "i1", "ownerId": "o1"}', {'Mcp-Session-Id': 'm1'}
    admit_granted_key(['agent'], Caller.key)
    admin, other_agent = Caller(), Caller()
    world = seed.seed(admin, None, other_agent)
    named = set(re.findall(r'\$\{(\w+)\}', FIXTURES.read_text())) - {'uuid'}
    assert named <= set(world)
    assert 'gpProposalId' in world
    assert admin.routes == ['POST /ogc/styles', 'POST /api/v1/console/content']
    assert other_agent.routes == ['POST /mcp']
