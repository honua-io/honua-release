"""HTTP framing regressions for the static Console edge."""
import hashlib
import http.client
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from agent_console_bundle_edge import CaseConsoleBundle, ConsoleBundleBinding
from test_console_static_bundle import BUNDLED, _valid_static_bundle_zip

FIRST_EVENT = b'data: first\n\n'
LAST_EVENT = b'data: done\n\n'


@contextmanager
def console_edge(handler):
    backend = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    worker = threading.Thread(target=backend.serve_forever, daemon=True)
    worker.start()
    bundle = _valid_static_bundle_zip()
    binding = ConsoleBundleBinding('sha256:' + hashlib.sha256(bundle).hexdigest(), BUNDLED)
    stack = SimpleNamespace(base_url=f'http://127.0.0.1:{backend.server_port}')
    try:
        edge = CaseConsoleBundle(stack, bundle, binding)
        try:
            yield edge
        finally:
            edge.close()
    finally:
        backend.shutdown()
        backend.server_close()
        worker.join(timeout=5)


def streaming_backend(framing, release):
    class Backend(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            if framing == 'length':
                self.send_header('Content-Length', str(len(FIRST_EVENT + LAST_EVENT)))
            elif framing == 'chunked':
                self.send_header('Transfer-Encoding', 'chunked')
            else:
                self.send_header('Connection', 'close')
                self.close_connection = True
            self.end_headers()
            self.write_event(FIRST_EVENT)
            if release.wait(timeout=8):
                self.write_event(LAST_EVENT)
                if framing == 'chunked':
                    self.wfile.write(b'0\r\n\r\n')
                    self.wfile.flush()

        def write_event(self, payload):
            if framing == 'chunked':
                payload = f'{len(payload):x}\r\n'.encode() + payload + b'\r\n'
            self.wfile.write(payload)
            self.wfile.flush()

    return Backend


@pytest.mark.parametrize('framing', ['length', 'chunked', 'close'])
def test_proxy_forwards_first_event_before_upstream_finishes(framing):
    release = threading.Event()
    with console_edge(streaming_backend(framing, release)) as edge:
        target = urlsplit(edge.url)
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=2)
        try:
            connection.request('GET', '/api/agent-workspace/studio/ai')
            response = connection.getresponse()
            assert response.status == 200
            assert response.getheader('Content-Type') == 'text/event-stream'
            assert response.getheader('Transfer-Encoding') is None
            assert response.getheader('Connection') == 'close'
            assert response.read(len(FIRST_EVENT)) == FIRST_EVENT
            assert not release.is_set()
            release.set()
            assert response.read() == LAST_EVENT
        finally:
            release.set()
            connection.close()


def test_head_preserves_lengths_without_writing_bodies():
    class Backend(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            self.send_response(200)
            self.send_header('Content-Length', '123')
            self.end_headers()

    with console_edge(Backend) as edge:
        target = urlsplit(edge.url)
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=2)
        try:
            for path, length in (('/_studio/app.mjs', len(b'export const studio = 1;')),
                                 ('/api/head', 123)):
                connection.request('HEAD', path)
                response = connection.getresponse()
                assert response.status == 200
                assert response.getheader('Content-Length') == str(length)
                assert response.read() == b''
        finally:
            connection.close()
