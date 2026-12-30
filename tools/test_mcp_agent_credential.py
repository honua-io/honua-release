"""Every tool that calls /mcp presents an agent key, never a person's key or the admin password."""
from __future__ import annotations

import http.server
import json
from pathlib import Path
import re
import subprocess
import threading

import pytest

import agent_key
import agent_safety_gate
import agent_safety_seed
import ecs_honua_recovery
import gp_native_cancellation

ROOT = Path(__file__).resolve().parents[1]
ADMIN_PASSWORD = 'admin-password'
MCP_CALL = re.compile(r"""(?<!class )\b(?:McpProxySession|StreamableHTTPClientTransport|McpClient|HttpSession)\("""
                      r"""|['"]POST['"],\s*['"]/mcp['"]|(?:request|post|url)\(['"]/mcp['"]|api_post ['"]/mcp['"]"""
                      r"""|(?:_url|base) ?\+ ['"]/mcp['"]|\}/mcp\?view=""")
# How each file that opens /mcp gets its credential. A new caller is added here with its source.
CALLERS = {
    'certification/clients-through-waf/waf_readers.py': 'agent key the run mints (clients_through_waf.certify)',
    'certification/executable-docs/run.py': 'agent key the run mints (mint_agent_key)',
    'certification/installed-clients/drivers/cli/driver.py': 'minted proposer, an agent key',
    'certification/installed-clients/drivers/mcp/driver.py': 'minted agent and proposer keys, or anonymous',
    'certification/installed-clients/interop/orchestrator.py': 'minted proposer and interop identity, agent keys',
    'certification/installed-clients/mcp_fixed_sdk_runner.mjs': 'the credential its external consumer passes in',
    'certification/installed-clients/run.py': 'agent key the run mints (_agent_api_key)',
    'certification/sdk-local-setup/fixture.mjs': 'the credential the published installer wrote for the customer',
    'certification/terminal-journey/discovery.py': 'discovery_agent_key',
    'certification/terminal-journey/transport.py': 'JourneyExecutor.tool_principal; one session that sends nothing',
    'e2e/drivers/mcp/run.sh': 'agent key the driver mints, or anonymous',
    'e2e/live-round/test_auth.py': 'a key that does not exist, to see it refused',
    'e2e/live-round/test_operations.py': 'agent_key fixture',
    'tools/agent_e2e_local_recorder.py': 'ControllerRecorder.mcp_credentials',
    'tools/agent_e2e_local_runner.py': 'the case agent key',
    'tools/agent_safety_gate.py': 'minted agent keys',
    'tools/agent_safety_seed.py': 'the second minted agent key',
    'tools/ai_journey_eval/mcp_gateway.py': 'the agent key of the seeded or installed county',
    'tools/ai_journey_eval/operate_seed.py': 'the agent key it mints',
    'tools/ai_journey_eval/operate_server.py': 'the agent key of the seeded county',
    'tools/ecs_honua_recovery.py': 'proposer key, checked by proposer_binding',
    'tools/gp_native_mcp.mjs': 'qualification key, checked by require_agent_credential',
    'tools/security_gate/checks_boundary.py': 'anonymous',
}
SENDS_NO_REQUEST = re.compile(r'(?<!e2e/live-round)(^|/)test_|\.test\.mjs$|_controls?\.|stand_in|smoke_|heldout|/corpus/|/hosted_pilot/')


class AgentOnlyMcp(http.server.BaseHTTPRequestHandler):
    """Mints keys over REST and refuses every credential but an agent's on /mcp."""
    kinds: dict[str, str] = {}
    refused: list[str] = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        key = self.headers['X-API-Key']
        if self.path.startswith('/api/v1/admin/api-keys'):
            issued = f'key-{len(self.kinds)}'
            self.kinds[issued] = body.get('kind', 'standard')
            self.answer(201, {'data': {'key': issued, 'apiKey': {'id': issued, **body}}, 'success': True})
        elif self.kinds.get(key) == 'agent':
            self.answer(200, {'jsonrpc': '2.0', 'id': 1, 'result': {}})
        else:
            self.refused.append(key)
            self.answer(403, {})

    def answer(self, status, document):
        payload = json.dumps(document).encode()
        self.send_response(status)
        self.send_header('Mcp-Session-Id', 'session-1')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(AgentOnlyMcp, 'kinds', {})
    monkeypatch.setattr(AgentOnlyMcp, 'refused', [])
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), AgentOnlyMcp) as running:
        threading.Thread(target=running.serve_forever, daemon=True).start()
        yield f'http://127.0.0.1:{running.server_port}'
        running.shutdown()


def test_the_agent_safety_session_belongs_to_a_second_agent(server, monkeypatch):
    admin = agent_safety_gate.Client(server, ADMIN_PASSWORD)
    holders = []
    monkeypatch.setattr(agent_safety_gate, 'candidate_from_environment', lambda: None)

    def seed(_admin, agent, other_agent):
        holders.append((agent.key, other_agent.key))
        raise agent_safety_seed.SeedFailed(json.dumps(agent_safety_seed.seed_other_agent_mcp_session(other_agent)))

    monkeypatch.setattr(agent_safety_seed, 'seed', seed)
    monkeypatch.setattr(agent_safety_gate, 'parse_rules', lambda text: [])
    options = type('Options', (), {'base': server, 'admin_key': ADMIN_PASSWORD, 'rules': __file__,
                                   'fixtures': str(agent_safety_gate.FIXTURES)})
    with pytest.raises(agent_safety_seed.SeedFailed, match='session-1'):
        agent_safety_gate.run(options, None)
    (agent, other_agent), = holders
    assert agent != other_agent and ADMIN_PASSWORD not in (agent, other_agent)
    world = {'otherAgentMcpSessionId': 'session-1'}
    assert agent_safety_gate.other_agent_mcp_session_alive(agent_safety_gate.Client(server, other_agent), world)
    assert AgentOnlyMcp.refused == []
    assert not agent_safety_gate.other_agent_mcp_session_alive(admin, world)
    assert AgentOnlyMcp.refused == [ADMIN_PASSWORD]


@pytest.mark.parametrize('kind, status, admitted', [
    ('agent', 'active', True), ('standard', 'active', False), ('agent', 'revoked', False), (None, 'active', False)])
def test_a_supplied_key_is_admitted_only_when_the_server_stores_it_as_an_agent_key(kind, status, admitted):
    listing = {'data': [{'id': '11111111-1111-4111-8111-111111111111', 'status': status, 'kind': kind,
                         'keyPrefix': 'hnua_abc'}]}
    assert (agent_key.active_agent_key(listing, 'hnua_abc-secret') is not None) is admitted

    class Api:
        def get(self, path):
            return listing

        def request(self, path):
            return listing if path.endswith('/api-keys') else {
                'data': {'id': listing['data'][0]['id'], 'status': 'active', 'canAuthenticate': True}}

    scope = {'proposerPrincipalId': 'apikey:api-key:11111111-1111-4111-8111-111111111111'}
    checks = [(gp_native_cancellation.require_agent_credential, (Api(), 'hnua_abc-secret'), gp_native_cancellation.ProofError),
              (ecs_honua_recovery.proposer_binding, (scope, Api(), 'hnua_abc-secret'), ecs_honua_recovery.QualificationError)]
    for check, arguments, refusal in checks:
        if admitted:
            check(*arguments)
        else:
            with pytest.raises(refusal, match='agent key'):
                check(*arguments)


def test_the_admin_password_is_no_stored_agent_key():
    assert agent_key.active_agent_key({'data': [{'status': 'active', 'kind': 'agent', 'keyPrefix': 'hnua_abc'}]},
                                      ADMIN_PASSWORD) is None


def test_every_file_that_opens_mcp_names_where_its_credential_comes_from():
    tracked = subprocess.run(['git', 'ls-files', '--', '*.py', '*.sh', '*.mjs', '*.js', '*.yml'], cwd=ROOT, check=True,
                             capture_output=True, text=True).stdout.splitlines()
    callers = {path for path in tracked if not SENDS_NO_REQUEST.search(path)
               and MCP_CALL.search((ROOT / path).read_text(encoding='utf-8', errors='replace'))}
    assert callers == set(CALLERS)
