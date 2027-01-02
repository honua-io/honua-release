"""A stand-in server for self-tests: it creates API keys over REST and refuses every key but an agent's on /mcp."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import http.server
import json
import threading

OPERATOR_KEY = 'admin-password'


class AgentOnlyServer(http.server.ThreadingHTTPServer):
    def __init__(self, tool_result: dict):
        super().__init__(('127.0.0.1', 0), _Handler)
        self.tool_result = tool_result
        self.permissions: dict[str, list[str]] = {}
        self.refused: list[str | None] = []
        self.accepted: list[str] = []

    @property
    def url(self) -> str:
        return f'http://127.0.0.1:{self.server_port}'


@contextmanager
def agent_only_server(tool_result: dict | None = None) -> Iterator[AgentOnlyServer]:
    with AgentOnlyServer(tool_result or {}) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server
        finally:
            server.shutdown()


class _Handler(http.server.BaseHTTPRequestHandler):
    server: AgentOnlyServer

    def do_GET(self):
        if self.path == '/api/v1/admin/connections':
            return self._answer(200, {'data': [{'connectionId': 'c1', 'storageType': 'managed', 'isActive': True}]})
        return self._answer(200, self.server.tool_result.get('structuredContent', {}))

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path.rstrip('/') == '/api/v1/admin/api-keys':
            return self._create(body)
        if self.path != '/mcp':
            return self._answer(404, {'error': 'no such route'})
        key = self.headers['X-API-Key']
        if 'agent' not in self.server.permissions.get(key, []):
            self.server.refused.append(key)
            return self._answer(403, {'error': 'this route accepts only an agent key'})
        self.server.accepted.append(key)
        result = self.server.tool_result if body['method'] == 'tools/call' else {'protocolVersion': '2025-06-18'}
        return self._answer(200, {'jsonrpc': '2.0', 'id': body.get('id'), 'result': result})

    def _create(self, body):
        if self.headers['X-API-Key'] != OPERATOR_KEY:
            return self._answer(401, {'error': 'only the operator creates keys'})
        if (body.get('kind') == 'agent') != ('agent' in body['permissions']):
            return self._answer(400, {'error': 'the agent grant and the agent kind go together'})
        secret = f'key-{len(self.server.permissions)}-secret'
        self.server.permissions[secret] = body['permissions']
        record = {'id': secret.removesuffix('-secret'), **body, 'status': 'active', 'keyPrefix': secret[:5]}
        return self._answer(201, {'data': {'key': secret, 'apiKey': record}, 'success': True})

    def _answer(self, status, document):
        payload = json.dumps(document).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Mcp-Session-Id', 'session-1')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass
