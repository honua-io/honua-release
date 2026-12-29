import json
import re

import pytest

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
    assert seed.agent_gp_job(admin, agent) == 'gp-1'
    assert approvals == [('https://localhost:8444', proposal, 'admin-key', '/tls/tls.crt')]
    assert agent.calls[1][1].endswith('/jobs/gp-1?f=json')


def test_an_agent_gp_plan_cannot_be_approved_without_https(monkeypatch):
    proposal = 'proposal-' + 'c' * 32
    monkeypatch.delenv('E2E_HTTPS_BASE', raising=False)
    agent = Fake((403, {'error': {'details': [f'proposalId: {proposal}']}}))
    with pytest.raises(seed.SeedFailed, match='E2E_HTTPS=on'):
        seed.agent_gp_job(Fake(), agent)


def test_every_fixture_placeholder_has_a_seeded_value(monkeypatch):
    monkeypatch.setattr(seed, 'sql', lambda statement: 'svc')
    monkeypatch.setattr(seed, 'seed_folder', lambda admin: 'f1')
    monkeypatch.setattr(seed, 'seed_layer', lambda admin: dict.fromkeys(
        ('connectionId', 'serviceName', 'serviceLayerIndex', 'storageLayerId', 'serviceId', 'table', 'publishTable'), '1'))
    monkeypatch.setattr(seed, 'agent_preview', lambda admin, agent: dict.fromkeys(
        ('intentId', 'gpJobId', 'gpJobVersion', 'artifactSha256', 'previewFingerprint'), '1'))

    class Admin:
        routes = []

        def call(self, method, path, body=None, headers=None):
            self.routes.append(f'{method} {path}')
            return 200, b'{"id": "i1", "ownerId": "o1"}', {'Mcp-Session-Id': 'm1'}
    world = seed.seed(Admin(), None)
    named = set(re.findall(r'\$\{(\w+)\}', FIXTURES.read_text())) - {'uuid'}
    assert named <= set(world)
    assert Admin.routes == ['POST /ogc/styles', 'POST /api/v1/console/content', 'POST /mcp']
