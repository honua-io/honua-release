"""The recording MCP proxy refuses an upstream answer over its size limit instead of cutting it off."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from agent_e2e_local_mcp_proxy import MAX_BODY, RecordingMcpProxy, UpstreamResponseTooLarge
import agent_e2e_local_runner as runner


def _fixed_upstream(payload):
    class FixedUpstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get('Content-Length') or 0))
            body = payload['body']
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), FixedUpstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_mcp_proxy_rejects_oversized_upstream_response(monkeypatch):
    payload = {'body': b'x' * (MAX_BODY + 100)}
    monkeypatch.setenv('HONUA_TEST_PROXY_KEY', 'test-key')
    server = _fixed_upstream(payload)
    proxy = RecordingMcpProxy(f'http://127.0.0.1:{server.server_port}/mcp', 'HONUA_TEST_PROXY_KEY', None, ())
    try:
        with pytest.raises(UpstreamResponseTooLarge):
            proxy.forward(b'{"jsonrpc":"2.0","id":42,"method":"tools/list"}', {})
        endpoint = proxy.start()
        try:
            req = Request(endpoint.url, data=b'{"jsonrpc":"2.0","id":42,"method":"tools/list"}',
                          headers={'Content-Type': 'application/json', endpoint.header: endpoint.token})
            with pytest.raises(HTTPError) as exc_info:
                urlopen(req)
            parsed = json.loads(exc_info.value.read())
            assert exc_info.value.code == 502 and exc_info.value.headers.get('Content-Type') == 'application/json'
            assert exc_info.value.headers.get('Mcp-Session-Id') is None
            assert parsed['id'] == 42 and parsed['error']['code'] == -32000
            assert 'size limit' in parsed['error']['message']
            exact = b'{"jsonrpc":"2.0","id":42,"result":{"pad":"' + b'a' * (MAX_BODY - 45) + b'"}}'
            assert len(exact) == MAX_BODY
            payload['body'] = exact
            status, raw, ctype, _ = proxy.forward(b'{"jsonrpc":"2.0","id":42,"method":"tools/list"}', {})
            assert status == 200 and raw == exact and ctype == 'application/json'
        finally:
            proxy.stop()
    finally:
        server.shutdown()
        server.server_close()


def test_mcp_proxy_recorded_oversized_response_is_unknown_outcome(monkeypatch, tmp_path):
    body = b'{"jsonrpc":"2.0","id":7,"result":{"pad":"' + b'a' * (MAX_BODY + 100) + b'"}}'
    injector_calls = []

    class RecordingInjector:
        def intercept(self, kind, action):
            return None

        def lose(self, kind, action, execution, status, raw):
            injector_calls.append(('lose', status, raw))
            return None

        def observe(self, kind, action, execution):
            injector_calls.append(('observe', execution))

    monkeypatch.setenv('HONUA_TEST_PROXY_KEY', 'test-key')
    server = _fixed_upstream({'body': body})
    action_log = runner.ActionLog(tmp_path / 'actions', 's1', ('honua_query_features',), 5)
    proxy = RecordingMcpProxy(f'http://127.0.0.1:{server.server_port}/mcp', 'HONUA_TEST_PROXY_KEY',
                              action_log, ('honua_query_features',), injector=RecordingInjector())
    try:
        message = {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
                   'params': {'name': 'honua_query_features', 'arguments': {}}}
        assert proxy.recorded(message, {}) == (502, b'', 'application/json', None)
        assert len(action_log.rows) == 1
        row = action_log.rows[0]
        assert row['status'] == 'unknown'
        assert not ({'resultRawSha256', 'resultRawPath', 'resultHttpStatus'} & row.keys())
        assert injector_calls == []
    finally:
        server.shutdown()
        server.server_close()
