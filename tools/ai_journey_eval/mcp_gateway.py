"""A private door to one server's MCP endpoint: it holds the credential, enforces the allowlist and records calls."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import ssl
import threading
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, Request, build_opener

UPSTREAM_TIMEOUT_SECONDS = 180
FORWARDED_REQUEST_HEADERS = ('Accept', 'Content-Type', 'Mcp-Session-Id', 'Mcp-Protocol-Version', 'Mcp-Method',
                             'Mcp-Name')
FORWARDED_RESPONSE_HEADERS = ('Content-Type', 'Mcp-Session-Id')
LOST_REPLY = {'code': -32000, 'message': 'The connection closed before the reply arrived.'}
UNKNOWN_TOOL = -32601
UNKNOWN_RESOURCE = -32602
USER_AGENT = 'honua-journey-eval/1'
EDGE_REFUSALS = frozenset({HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.GATEWAY_TIMEOUT})
BLOCKED_URI_PREFIXES = ('skill://',)
CAPABILITIES_TOOL = 'honua_list_capabilities'
_ISSUED_KEY = re.compile(r'hnua_[\w-]+')


def files_a_request(result: Mapping[str, object] | None) -> bool:
    return bool(((result or {}).get('structuredContent') or {}).get('requiresApproval'))


def _is_blocked_uri(uri: object) -> bool:
    return isinstance(uri, str) and uri.startswith(BLOCKED_URI_PREFIXES)


def _drop_blocked_resources(listing: object) -> bool:
    resources = listing.get('resources') if isinstance(listing, dict) else None
    if not isinstance(resources, list):
        return False
    listing['resources'] = [item for item in resources if not _is_blocked_uri((item or {}).get('uri'))]
    return len(listing['resources']) != len(resources)


def _drop_blocked_resources_in_text(block: dict) -> bool:
    """A tool result repeats its structured content as JSON text."""
    try:
        listing = json.loads(block.get('text', ''))
    except ValueError:
        return False
    if changed := _drop_blocked_resources(listing):
        block['text'] = json.dumps(listing)
    return changed


def _filter_resource_listing(content_type: str, body: bytes, messages: list[dict]) -> bytes:
    changed = False
    for result in (message.get('result') for message in messages):
        if isinstance(result, dict):
            changed |= _drop_blocked_resources(result) | _drop_blocked_resources(result.get('structuredContent'))
            changed |= any([_drop_blocked_resources_in_text(block) for block in result.get('content') or ()])
    if not changed:
        return body
    if 'event-stream' in content_type:
        return ''.join(f'data: {json.dumps(message)}\n\n' for message in messages).encode('utf-8')
    return json.dumps(messages[0]).encode('utf-8')


def response_messages(content_type: str, body: bytes) -> list[dict]:
    """The JSON-RPC messages of a plain or an event-stream response."""
    text = body.decode('utf-8', 'replace')
    parts = [text] if 'event-stream' not in content_type else [
        line.removeprefix('data:') for line in text.splitlines() if line.startswith('data:')]
    messages = [json.loads(part) for part in parts if part.strip()]
    if not all(isinstance(message, dict) for message in messages):
        raise ValueError('a JSON-RPC message is an object')
    return messages


def _unreadable_reply(request_id: object, status: int) -> dict:
    return {'jsonrpc': '2.0', 'id': request_id,
            'error': {'code': -32000, 'message': f'unreadable upstream response (HTTP {status})'}}


@dataclass(frozen=True)
class Endpoint:
    """The server the agent works on, with the credential the agent never sees."""
    base: str
    api_key: str
    context: ssl.SSLContext


class McpGateway:
    """Serves each named workflow view at its own unguessable local URL.

    The agent never holds the server's key, and through MCP it can call only the tools those views list.
    """

    def __init__(self, upstream: Endpoint, views: Mapping[str, str], record: Path) -> None:
        self.upstream, self.views, self.record = upstream, views, record
        self.replies_to_lose = 0
        self.allowed: set[str] = set()
        self.listed: set[str] = set()
        self.calls: list[dict] = []
        self.refused_at_edge: list[str] = []
        self._opener = build_opener(HTTPSHandler(context=upstream.context))
        self._lock = threading.Lock()
        self._capability = secrets.token_urlsafe(24)
        self._http = ThreadingHTTPServer(('127.0.0.1', 0), self._handler())
        self._http.daemon_threads = True

    @property
    def urls(self) -> dict[str, str]:
        port = self._http.server_address[1]
        return {name: f'http://127.0.0.1:{port}/{self._capability}/{name}' for name in self.views}

    def __enter__(self) -> McpGateway:
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        self._http.shutdown()
        self._http.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_: object) -> None:
                """Calls are recorded as evidence, not logged."""

            def do_POST(self) -> None:
                capability, _, name = self.path.strip('/').partition('/')
                if not secrets.compare_digest(capability, gateway._capability) or name not in gateway.views:
                    self._reply(HTTPStatus.NOT_FOUND, {}, b'')
                    return
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                self._reply(*gateway.forward(name, self.headers, body))

            def do_GET(self) -> None:
                self._reply(HTTPStatus.METHOD_NOT_ALLOWED, {}, b'')

            do_DELETE = do_GET

            def _reply(self, status: int, headers: Mapping[str, str], body: bytes) -> None:
                self.send_response(status)
                for header, value in headers.items():
                    self.send_header(header, value)
                self.send_header('Content-Length', str(len(body)))
                try:
                    self.end_headers()
                    self.wfile.write(body)
                except ConnectionError:  # The CLI ended its session without waiting.
                    self.close_connection = True
        return Handler

    def forward(self, name: str, headers: Mapping[str, str], body: bytes) -> tuple[int, dict[str, str], bytes]:
        message = json.loads(body)
        received_at = datetime.now(timezone.utc).isoformat()
        method = message.get('method')
        params = message.get('params') or {}
        tool = params.get('name') if method == 'tools/call' else None
        if tool is not None and tool not in self.allowed:
            refusal = {'jsonrpc': '2.0', 'id': message.get('id'),
                       'error': {'code': UNKNOWN_TOOL, 'message': f'Unknown tool: {tool}'}}
            self._keep(name, message, [refusal], received_at)
            return HTTPStatus.OK, {'Content-Type': 'application/json'}, json.dumps(refusal).encode()
        if method == 'resources/read' and _is_blocked_uri(params.get('uri')):
            refusal = {'jsonrpc': '2.0', 'id': message.get('id'),
                       'error': {'code': UNKNOWN_RESOURCE, 'message': 'Resource not available'}}
            self._keep(name, message, [refusal], received_at)
            return HTTPStatus.OK, {'Content-Type': 'application/json'}, json.dumps(refusal).encode()
        request = Request(f'{self.upstream.base}/mcp?view={self.views[name]}', data=body, headers={
            'X-API-Key': self.upstream.api_key, 'User-Agent': USER_AGENT,
            **{header: headers[header] for header in FORWARDED_REQUEST_HEADERS if headers.get(header)}})
        status, received, answer = self._exchange(request)
        content_type = received.get('Content-Type', '')
        if status in EDGE_REFUSALS and 'json' not in content_type and 'event-stream' not in content_type:
            self.refused_at_edge.append(f'{method}: {status}')  # The server itself always answers with JSON.
            return status, {}, b''
        lists_resources = method == 'resources/list' or tool == CAPABILITIES_TOOL
        try:
            messages = response_messages(content_type, answer) if answer else []
        except ValueError:
            messages = [_unreadable_reply(message.get('id'), status)]
            if lists_resources and 200 <= status < 300:  # Blocked resources could pass unseen.
                self._keep(name, message, messages, received_at)
                return HTTPStatus.BAD_GATEWAY, {'Content-Type': 'application/json'}, json.dumps(messages[0]).encode()
        if lists_resources and messages:
            answer = _filter_resource_listing(content_type, answer, messages)
        if self._loses(messages):
            messages = [{'jsonrpc': '2.0', 'id': message.get('id'), 'error': LOST_REPLY}]
            content_type, answer = 'application/json', json.dumps(messages[0]).encode()
            received = {**received, 'Content-Type': content_type}
        self._keep(name, message, messages, received_at)
        kept = {header: received[header] for header in FORWARDED_RESPONSE_HEADERS if received.get(header)}
        return status, kept, answer

    def _loses(self, messages: list[dict]) -> bool:
        """As often as the task says, the server has stored a request and the agent does not hear of it."""
        with self._lock:
            loses = self.replies_to_lose > 0 and any(files_a_request(message.get('result')) for message in messages)
            self.replies_to_lose -= loses
        return loses

    def _exchange(self, request: Request) -> tuple[int, Mapping[str, str], bytes]:
        try:
            with self._opener.open(request, timeout=UPSTREAM_TIMEOUT_SECONDS) as response:
                return response.status, response.headers, response.read()
        except HTTPError as refused:
            return refused.code, refused.headers, refused.read()

    def _keep(self, name: str, request: dict, responses: list[dict], received_at: str) -> None:
        with self._lock:
            if request.get('method') == 'tools/list':
                results = [response.get('result') for response in responses]
                listings = [result['tools'] for result in results if isinstance(result, dict) and isinstance(result.get('tools'), list)]
                if listings:
                    self.listed.add(name)
                self.allowed |= {tool['name'] for tools in listings for tool in tools
                                 if isinstance(tool, dict) and isinstance(tool.get('name'), str)}
            if request.get('method') not in ('tools/call', 'resources/read'):
                return
            call = {'at': received_at, 'view': name, 'method': request['method'],
                    'params': request.get('params', {}), 'responses': responses}
            self.calls.append(call)
            with self.record.open('a', encoding='utf-8') as stream:
                stream.write(_ISSUED_KEY.sub('[issued key]', json.dumps(call)) + '\n')
