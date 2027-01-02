"""Every tool that calls /mcp presents an agent key, never a person's key or the admin password."""
from __future__ import annotations

from contextlib import contextmanager
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import types
from unittest import mock
import urllib.request

import pytest

import agent_key
from agent_only_stand_in import OPERATOR_KEY as ADMIN_PASSWORD, agent_only_server
import agent_safety_gate
import agent_safety_seed
import ecs_honua_recovery
import gp_native_cancellation

ROOT = Path(__file__).resolve().parents[1]
FEATURES = 60
COUNT = {'isError': False, 'structuredContent': {'count': FEATURES}}
KEY_ID = '11111111-1111-4111-8111-111111111111'


@pytest.fixture(autouse=True)
def no_admitted_credential(monkeypatch):
    monkeypatch.setenv(agent_key.ADMITTED, '')


@pytest.fixture
def server():
    with agent_only_server(COUNT) as running:
        yield running


def create(server, permissions):
    def post(body):
        request = urllib.request.Request(server.url + agent_key.API_KEYS, json.dumps(body).encode(),
                                         {'X-API-Key': ADMIN_PASSWORD}, method='POST')
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)['data']
    return agent_key.issue_key(post, agent_key.KeyRequest('self-test', permissions)).secret


def test_only_a_key_created_with_the_agent_grant_gets_the_mcp_address(server):
    agent = create(server, agent_key.READING_AGENT_GRANTS)
    person = create(server, ('admin', 'agent:workspace'))
    assert agent_key.mcp_url(server.url + '/', agent) == server.url + '/mcp'
    for credential in (person, ADMIN_PASSWORD, ''):
        with pytest.raises(agent_key.NotAnAgentCredential):
            agent_key.mcp_path(credential)


def test_a_key_the_server_did_not_create_as_an_agents_is_refused():
    reply = {'key': 'secret', 'apiKey': {'id': KEY_ID, 'kind': 'standard'}}
    with pytest.raises(agent_key.NotAnAgentCredential):
        agent_key.issue_key(lambda body: reply, agent_key.KeyRequest('self-test', agent_key.FULL_AGENT_GRANTS))
    assert not agent_key.is_admitted('secret')


def test_a_driver_this_process_starts_knows_the_admitted_key(server):
    agent = create(server, agent_key.READING_AGENT_GRANTS)
    code = 'import agent_key, sys; agent_key.mcp_path(sys.argv[1])'
    run = [subprocess.run([sys.executable, '-c', code, key], env={**os.environ, 'PYTHONPATH': str(ROOT / 'tools')},
                          capture_output=True, check=False).returncode for key in (agent, ADMIN_PASSWORD)]
    assert run[0] == 0 and run[1] != 0


def test_the_agent_safety_session_belongs_to_a_second_agent(server, monkeypatch):
    holders = []

    def seed(_admin, agent, other_agent):
        holders.append((agent.key, other_agent.key))
        raise agent_safety_seed.SeedFailed(json.dumps(agent_safety_seed.seed_other_agent_mcp_session(other_agent)))

    monkeypatch.setattr(agent_safety_seed, 'seed', seed)
    monkeypatch.setattr(agent_safety_gate, 'parse_rules', lambda text: [])
    options = types.SimpleNamespace(base=server.url, admin_key=ADMIN_PASSWORD, rules=__file__,
                                    fixtures=str(agent_safety_gate.FIXTURES))
    with pytest.raises(agent_safety_seed.SeedFailed, match='session-1'):
        agent_safety_gate.run(options, None)
    (agent, other_agent), = holders
    assert agent != other_agent and server.accepted == [other_agent] and server.refused == []
    world = {'otherAgentMcpSessionId': 'session-1'}
    assert agent_safety_gate.other_agent_mcp_session_alive(agent_safety_gate.Client(server.url, other_agent), world)


def test_the_mcp_driver_sends_only_the_agent_key_it_creates(server, tmp_path):
    subprocess.run(['bash', str(ROOT / 'e2e/drivers/mcp/run.sh')], check=True, capture_output=True, timeout=120,
                   env={**os.environ, 'E2E_BASE': server.url, 'E2E_API_KEY': ADMIN_PASSWORD, 'E2E_OUT': str(tmp_path)})
    (created, permissions), = server.permissions.items()
    assert 'agent' in permissions and set(server.accepted) == {created}
    assert set(server.refused) == {None}


def test_the_live_round_counts_features_with_an_agent_key(server):
    with live_round_modules():
        operations, live_stack = importlib.import_module('test_operations'), importlib.import_module('live_stack')
        stack = live_stack.StackClient(server.url, ADMIN_PASSWORD, 'self-test')
        _, key = live_stack.RoundResources(stack, 'round').create_key('agent', agent_key.READING_AGENT_GRANTS)
        layer = live_stack.PublishedLayer(1, 'svc', 0, 'points', 4326)
        operations.test_mcp_counts_match_the_feature_service(stack, layer, key)
        assert set(server.accepted) == {key} and server.refused == []
        with pytest.raises(agent_key.NotAnAgentCredential):
            operations.mcp_call(stack, stack.api_key, {'name': 'honua_query_features', 'arguments': {}})
    assert server.refused == []


def test_the_live_round_revokes_a_key_the_server_made_a_persons():
    with live_round_modules():
        live_stack = importlib.import_module('live_stack')
        reply = {'data': {'key': 'secret', 'apiKey': {'id': KEY_ID, 'kind': 'standard'}}}
        connections = [{'connectionId': 'c1', 'storageType': 'managed', 'isActive': True}]
        stack = types.SimpleNamespace(json=lambda *_args, **_options: reply, admin_data=lambda *_args: connections)
        resources = live_stack.RoundResources(stack, 'round')
        with pytest.raises(agent_key.NotAnAgentCredential):
            resources.create_key('agent', agent_key.READING_AGENT_GRANTS)
    assert resources.keys == [KEY_ID]


def listing(kind, status):
    return {'data': [{'id': KEY_ID, 'status': status, 'kind': kind, 'keyPrefix': 'hnua_abc'}]}


@pytest.mark.parametrize('kind, status', [('standard', 'active'), ('agent', 'revoked'), (None, 'active')])
def test_a_supplied_key_that_is_no_active_agent_key_opens_no_session(kind, status):
    api = types.SimpleNamespace(get=lambda path: listing(kind, status), request=lambda path: listing(kind, status))
    with pytest.raises(agent_key.NotAnAgentCredential, match='not an active agent key'):
        gp_native_cancellation.installed_mcp(api, 'https://cell.example', 'hnua_abc-secret')
    with pytest.raises(ecs_honua_recovery.QualificationError, match='agent key'):
        ecs_honua_recovery.proposer_binding({'proposerPrincipalId': KEY_ID}, api, 'hnua_abc-secret')
    with pytest.raises(agent_key.NotAnAgentCredential):
        ecs_honua_recovery.Http('https://cell.example', 'hnua_abc-secret').tool('honua_query_features', {})


def test_a_supplied_agent_key_opens_the_session():
    effective = {'data': {'id': KEY_ID, 'status': 'active', 'canAuthenticate': True}}
    api = types.SimpleNamespace(get=lambda path: listing('agent', 'active'),
                                request=lambda path: listing('agent', 'active') if path == agent_key.API_KEYS else effective)
    assert gp_native_cancellation.installed_mcp(api, 'https://cell.example', 'hnua_abc-secret').submitted_job is None
    ecs_honua_recovery.proposer_binding({'proposerPrincipalId': KEY_ID}, api, 'hnua_abc-secret')
    assert agent_key.admit_listed_key(listing('agent', 'active'), ADMIN_PASSWORD) is None


def test_the_ecs_tool_call_reaches_a_server_that_accepts_only_agents(server):
    key = create(server, agent_key.READING_AGENT_GRANTS)
    assert ecs_honua_recovery.Http(server.url, key).tool('honua_query_features', {}) == {'count': FEATURES}
    assert set(server.accepted) == {key} and server.refused == []


@pytest.fixture
def cancellation_arguments(tmp_path, monkeypatch):
    plan = json.dumps({'plan': {'steps': [{'kind': 'Geoprocess', 'processId': 'gdal.ogr2ogr'}]}})
    (tmp_path / 'plan.json').write_text(plan)
    (tmp_path / 'config.json').write_text(json.dumps({
        'endpoint': 'https://cell.example', 'workloadSha256': gp_native_cancellation.sha(plan.encode())}))
    monkeypatch.setenv('HONUA_GP_MCP_API_KEY', 'hnua_abc-secret')
    monkeypatch.setattr(sys, 'argv', ['gp', '--live', '--config', str(tmp_path / 'config.json'), '--plan',
                                      str(tmp_path / 'plan.json'), '--output', str(tmp_path / 'receipt.json')])
    return tmp_path / 'receipt.json'


def test_the_cancellation_receipt_says_why_the_key_was_refused(cancellation_arguments, monkeypatch):
    api = types.SimpleNamespace(get=lambda path: listing('standard', 'active'))
    monkeypatch.setattr(gp_native_cancellation, 'Api', lambda *arguments: api)
    assert gp_native_cancellation.main() == 1
    assert 'not an active agent key' in json.loads(cancellation_arguments.read_text())['reason']


@contextmanager
def live_round_modules():
    """The live round's own modules, over urllib: the self-test runner installs neither requests nor protobuf."""
    path = [str(ROOT / 'e2e/live-round'), *sys.path]
    with mock.patch.dict(sys.modules), mock.patch.object(sys, 'path', path):
        for name in ('conftest', 'probes', 'live_stack', 'grpc_web', 'test_writes', 'test_operations'):
            sys.modules.pop(name, None)
        sys.modules.update({'requests': types.SimpleNamespace(Session=UrllibSession, Response=object),
                            'grpc_web': mock.MagicMock()})
        yield


class UrllibSession:
    def __init__(self):
        self.headers = {}

    def request(self, method, url, **options):
        body = json.dumps(options['json']).encode() if 'json' in options else None
        request = urllib.request.Request(url, body, options['headers'], method=method)
        with urllib.request.urlopen(request, timeout=options['timeout']) as response:
            text = response.read().decode()
            return types.SimpleNamespace(ok=True, status_code=response.status, text=text, headers=response.headers,
                                         json=lambda: json.loads(text))
