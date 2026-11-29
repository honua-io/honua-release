#!/usr/bin/env python3
"""Minimal local HTTP/TCP sink for verifying outbound URL blocking in security regression gates."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from urllib.parse import urlsplit

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8089
HTTP_OK = 200
HTTP_FOUND = 302
HTTP_NOT_FOUND = 404
MAX_READ_BYTES = 65536
LOOPBACK_REDIRECT_URL = "http://127.0.0.1:8080/healthz/ready"


class SinkState:
    """Thread-safe log of inbound HTTP and raw TCP probe attempts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: list[dict[str, str]] = []

    def record(self, method: str, path: str) -> int:
        entry = {
            "method": method,
            "path": path,
            "receivedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        with self._lock:
            self._hits.append(entry)
            return len(self._hits)

    def snapshot(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class OutboundSinkServer(ThreadingHTTPServer):
    """Threading HTTP server carrying a SinkState instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int]) -> None:
        self.state = SinkState()
        super().__init__(server_address, _SinkHandler)


class _SinkHandler(BaseHTTPRequestHandler):
    server: OutboundSinkServer
    _seen_http: bool = False

    def setup(self) -> None:
        super().setup()
        self._seen_http = False

    def log_message(self, *args: object) -> None:
        return

    def handle_one_request(self) -> None:
        try:
            self.raw_requestline = self.rfile.readline(MAX_READ_BYTES + 1)
            if not self.raw_requestline:
                self._record_empty_connect()
                self.close_connection = True
                return
            if not self.parse_request():
                self.server.state.record("TCP", "<non-http>")
                return
            self._seen_http = True
            self._dispatch_method()
        except TimeoutError:
            self.close_connection = True

    def _record_empty_connect(self) -> None:
        if not self._seen_http:
            self.server.state.record("TCP", "<connect-only>")

    def _dispatch_method(self) -> None:
        handler = getattr(self, f"do_{self.command}", None)
        if handler is None:
            self.server.state.record(self.command, self.path)
            self._send_json(HTTP_NOT_FOUND, {"error": "method_not_allowed"})
            return
        handler()
        self.wfile.flush()

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_redirect(self, location: str) -> None:
        self.send_response(HTTP_FOUND)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _drain_body(self) -> None:
        raw_len = self.headers.get("Content-Length", "0")
        length = min(int(raw_len), MAX_READ_BYTES) if raw_len.isdigit() else 0
        if length > 0:
            self.rfile.read(length)

    def do_GET(self) -> None:  # noqa: N802
        route = urlsplit(self.path).path
        if route == "/audit":
            self._send_json(HTTP_OK, {"hits": self.server.state.snapshot()})
            return
        if route == "/health":
            self._send_json(HTTP_OK, {"status": "ok"})
            return
        if route == "/probe":
            count = self.server.state.record("GET", self.path)
            self._send_json(HTTP_OK, {"recorded": True, "count": count, "path": self.path})
            return
        if route == "/redirect-private":
            self.server.state.record("GET", self.path)
            self._send_redirect(LOOPBACK_REDIRECT_URL)
            return
        self._send_json(HTTP_NOT_FOUND, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        self._drain_body()
        route = urlsplit(self.path).path
        if route == "/reset":
            self.server.state.reset()
            self._send_json(HTTP_OK, {"reset": True, "hits": 0})
            return
        if route == "/probe":
            count = self.server.state.record("POST", self.path)
            self._send_json(HTTP_OK, {"recorded": True, "count": count, "path": self.path})
            return
        self._send_json(HTTP_NOT_FOUND, {"error": "not_found"})


def create_sink_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> OutboundSinkServer:
    return OutboundSinkServer((host, port))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the local outbound probe sink.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    server = create_sink_server(args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
