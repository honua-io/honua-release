"""What the gateway does with an upstream answer that is no JSON-RPC message."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ssl
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from ai_journey_eval.mcp_gateway import CAPABILITIES_TOOL, Endpoint, McpGateway


@contextmanager
def _serve_responses(tmp_path, responses):
    queue = list(responses)

    class ScriptedUpstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            status, content_type, body = queue.pop(0)
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), ScriptedUpstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        upstream = Endpoint(f'http://127.0.0.1:{server.server_port}', 'agent-key', ssl.create_default_context())
        with McpGateway(upstream, {'ops': 'operate'}, tmp_path / 'calls.jsonl') as door:
            yield door
    finally:
        server.shutdown()
        server.server_close()


def _raw_rpc(url, method, *, request_id=1, params=None):
    return Request(url, json.dumps({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params or {}}).encode(),
                   {'Content-Type': 'application/json'})


@pytest.mark.parametrize('content_type,body', [
    ('text/plain', b'Bad Gateway'),
    ('text/html', b'<html><body>502 Bad Gateway</body></html>'),
])
def test_an_unreadable_error_reaches_the_agent_as_it_is_and_is_recorded(tmp_path, content_type, body):
    with _serve_responses(tmp_path, [(502, content_type, body)]) as door:
        door.allowed.add('look')
        with pytest.raises(HTTPError) as refused:
            urlopen(_raw_rpc(door.urls['ops'], 'tools/call', params={'name': 'look'}))
        assert (refused.value.code, refused.value.headers['Content-Type'], refused.value.read()) == (502, content_type, body)
    [call] = [json.loads(line) for line in (tmp_path / 'calls.jsonl').read_text(encoding='utf-8').splitlines()]
    assert call['responses'][0]['error'] == {'code': -32000, 'message': 'unreadable upstream response (HTTP 502)'}


def test_tools_list_non_json_or_non_dict_error_is_not_marked_listed(tmp_path):
    responses = [
        (502, 'text/plain', b'Bad Gateway'),
        (502, 'application/json', b'"upstream string error"'),
        (502, 'application/json', b'null'),
    ]
    with _serve_responses(tmp_path, responses) as door:
        for _, expected_type, expected_body in responses:
            with pytest.raises(HTTPError) as exc_info:
                urlopen(_raw_rpc(door.urls['ops'], 'tools/list'))
            assert exc_info.value.code == 502
            assert exc_info.value.headers['Content-Type'] == expected_type
            assert exc_info.value.read() == expected_body
            assert 'ops' not in door.listed


@pytest.mark.parametrize('content_type,body', [
    ('text/event-stream', b'data: {"bad": \n\ndata: {"result":{"resources":[{"uri":"skill://secret"}]}}\n\n'),
    ('application/json', b'{"result":{"resources":[{"uri":"skill://secret"}]}'),
])
@pytest.mark.parametrize('method,params', [('resources/list', {}), ('tools/call', {'name': CAPABILITIES_TOOL})])
def test_an_unreadable_listing_of_resources_is_refused(tmp_path, content_type, body, method, params):
    with _serve_responses(tmp_path, [(200, content_type, body)]) as door:
        door.allowed.add(CAPABILITIES_TOOL)
        with pytest.raises(HTTPError) as exc_info:
            urlopen(_raw_rpc(door.urls['ops'], method, request_id=9, params=params))
        assert exc_info.value.code == 502
        payload = exc_info.value.read()
        assert b'skill://' not in payload
        parsed = json.loads(payload)
        assert parsed['id'] == 9 and parsed['error']['code'] == -32000


def test_non_dict_json_error_on_resources_list_is_forwarded(tmp_path):
    with _serve_responses(tmp_path, [(502, 'application/json', b'"gateway error"')]) as door:
        with pytest.raises(HTTPError) as exc_info:
            urlopen(_raw_rpc(door.urls['ops'], 'resources/list'))
        assert exc_info.value.code == 502
        assert exc_info.value.read() == b'"gateway error"'


@pytest.mark.parametrize('result', ['text', {'tools': 'text'}, {'tools': ['text', {}, {'name': 3}]}])
def test_a_malformed_tool_list_allows_nothing_and_keeps_the_connection(tmp_path, result):
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': result}).encode()
    with _serve_responses(tmp_path, [(200, 'application/json', body)]) as door:
        with urlopen(_raw_rpc(door.urls['ops'], 'tools/list')) as reply:
            assert reply.read() == body
        assert door.allowed == set()
