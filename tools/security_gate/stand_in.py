"""A candidate server for the security gate's unit tests, with a switch for every fault the gate has to find."""
from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import socket
import time
from urllib.parse import parse_qs, urlsplit
import urllib.request

from server_answer_shapes import (
    PROTOCOL_PROBLEM, failure, geoservices_refusal, odata_refusal, problem, soap_refusal, wfs_refusal, wms_refusal, wps_refusal,
)

from .sign_in_routes import SIGN_IN_REFUSAL, SIGN_IN_ROUTES
from .xml_routes import FILTER_XML_REFUSAL, SOAP_PATH, SOAP_READER_REFUSAL, WPS_PATH, WPS_READER_REFUSAL

ADMIN_TEST_KEY = "unit-test-ephemeral-admin-key-987654"
CSRF_TEST_TOKEN = "csrf-token-unit-test"
SESSION_TEST_COOKIE = "honua_admin_session=valid-session-unit-test"
DRAWN_MAP = b"\x89PNG\r\n\x1a\n the zoning layer"
DRAWN_IN_ANOTHER_STYLE = DRAWN_MAP + b" in another style"
WFS_CAPABILITIES = b"""<?xml version="1.0" encoding="UTF-8"?>
<wfs:WFS_Capabilities version="2.0.0" xmlns:wfs="http://www.opengis.net/wfs/2.0">
<FeatureTypeList><FeatureType><Name>maui_zoning</Name></FeatureType></FeatureTypeList>
</wfs:WFS_Capabilities>"""
MAP_CAPABILITIES = b"""<?xml version="1.0" encoding="UTF-8"?>
<WMS_Capabilities version="1.3.0" xmlns="http://www.opengis.net/wms"><Capability><Layer><Title>Zoning</Title>
<Layer queryable="1"><Name>maui_zoning</Name><EX_GeographicBoundingBox>
<westBoundLongitude>-156.7</westBoundLongitude><eastBoundLongitude>-156.4</eastBoundLongitude>
<southBoundLatitude>20.7</southBoundLatitude><northBoundLatitude>20.9</northBoundLatitude>
</EX_GeographicBoundingBox></Layer></Layer></Capability></WMS_Capabilities>"""
LISTED_LAYER = "maui_zoning"
XML_ROUTES = {WPS_PATH: (wps_refusal, WPS_READER_REFUSAL), SOAP_PATH: (soap_refusal, SOAP_READER_REFUSAL)}
XML_ANSWERS = {
    WPS_PATH: b'<wps:Capabilities xmlns:wps="http://www.opengis.net/wps/2.0"/>',
    SOAP_PATH: b'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"/>'}
XML_DEPTH_LIMIT = 128
XML_TAG = re.compile(r"<([^<>]*)>")
ENTITY = re.compile(r'<!ENTITY (\w+) "([^"]*)">')
LONGEST_STYLE_DOCUMENT = 4096


@dataclass
class FaultConfig:
    sink_url: str = ""
    trigger_outbound_hit: bool = False
    trigger_raw_tcp_hit: bool = False
    connection_test_200_fail: bool = False
    reject_all_auth: bool = False
    missing_resources: bool = False
    disable_cross_site_guard: bool = False
    cross_site_returns_400_csrf: bool = False
    same_origin_returns_400_csrf: bool = False
    mcp_response_mode: str = "http_401"
    leak_npgsql_on_parser: bool = False
    fail_500_on_parser: bool = False
    geoservices_error_code: int = 0
    fail_500_on_resource: bool = False
    allow_unauth_connections: bool = False
    seed_row_count: int = 162
    uncapped_features: int = 0
    readiness_status: int = 200
    readiness_delay_s: float = 0.0
    # What the routes that need an admin key do: "are missing", "answer everyone", "refuse everyone", "fail" or "refuse for another reason".
    sign_in_routes: str = ""
    # What WPS and SOAP do with XML they should refuse: "accepts", "fails", "stays silent", "refuses a parameter"; or "refuses everything".
    xml_reader: str = ""
    # What the map route does with a style document: "refuses", "fails" or "draws".
    style_document: str = ""
    # Override refusal text to simulate an earlier stage (scheme check, input guard) answering first.
    upload_url_refusal: str = ""
    connection_test_refusal: str = ""
    early_input_guard: bool = False
    filter_xml_reaction: str = ""
    filter_xml_leak: str = ""
    drawn_map: bytes = DRAWN_MAP
    silence_s: float = 1.0


class StandInServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, faults: FaultConfig) -> None:
        self.faults = faults
        super().__init__(("127.0.0.1", 0), StandInHandler)


FEATURESERVER_LAYER_INDEX = 0
# The seeded service's layers by the id that OGC API and OData use.
STORAGE_IDS = {"2", "7"}
LAYER_IN_PATH = re.compile(r"/(?:collections/(?P<collection>\w+)|Layers\((?P<odata>\w+)\)|FeatureServer/(?P<index>\w+))(?:/|$)")


def names_an_unknown_layer(path: str) -> bool:
    found = LAYER_IN_PATH.search(path)
    if found is None:
        return False
    if found["index"]:
        return found["index"] != str(FEATURESERVER_LAYER_INDEX)
    return (found["collection"] or found["odata"]) not in STORAGE_IDS


def is_readable_xml(document: bytes) -> bool:
    """Whether every element is closed in order and none lies too deep. No XML parser sees the request."""
    text = document.decode("utf-8", errors="replace").strip()
    if text.startswith("<?xml "):
        text = text.partition("?>")[2].lstrip()
    open_elements: list[str] = []
    for tag in XML_TAG.finditer(text):
        name = (tag[1].strip("/").split() or [""])[0]
        if not name[:1].isalpha():
            return False
        if tag[1].startswith("/"):
            if not open_elements or open_elements.pop() != name:
                return False
        elif not tag[1].endswith("/"):
            open_elements.append(name)
        if len(open_elements) >= XML_DEPTH_LIMIT or (not open_elements and tag.end() < len(text)):
            return False
    return not open_elements and text.startswith("<") and "<" not in XML_TAG.sub("", text) and "&" not in text


def restyles_the_layer(document: str) -> bool:
    """Whether a reader that resolves the gate's two entities finds a fill for the listed layer. No XML parser sees the request."""
    entities = ENTITY.findall(document)
    if len(entities) > 2 or len(document) > LONGEST_STYLE_DOCUMENT:
        return False
    for name, value in reversed(entities):
        document = document.replace(f"&{name};", value)
    return f"<NamedLayer><Name>{LISTED_LAYER}</Name>" in document and "<Fill>" in document


class StandInHandler(BaseHTTPRequestHandler):
    server: StandInServer

    def log_message(self, *args: object) -> None:
        return

    def _write_response(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reply_json(self, status: int, payload: dict[str, object]) -> None:
        self._write_response(status, json.dumps(payload).encode("utf-8"))

    def _refuse_admin(self, status: int, detail: str) -> None:
        self._reply_json(status, problem(status, detail))

    def _refuse_protocol(self, status: int, detail: str) -> None:
        """Each protocol refuses in its own format; FeatureServer does so with HTTP 200."""
        path = urlsplit(self.path).path
        if path == "/wfs":
            self._write_response(status, wfs_refusal(detail).encode("utf-8"))
        elif path.endswith("/wms"):
            self._write_response(status, wms_refusal(detail).encode("utf-8"))
        elif path.startswith("/rest/services/"):
            self._reply_json(200, geoservices_refusal(status, detail))
        elif path.startswith("/odata/"):
            self._reply_json(status, odata_refusal(status, detail))
        else:
            self._reply_json(status, problem(status, detail, PROTOCOL_PROBLEM))

    def _reply_with_cookie(self, status: int, payload: dict[str, object] | None, cookie: str) -> None:
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        raw_len = self.headers.get("Content-Length", "0")
        return self.rfile.read(int(raw_len)) if raw_len.isdigit() and int(raw_len) > 0 else b""

    def _has_valid_api_key(self) -> bool:
        return not self.server.faults.reject_all_auth and self.headers.get("X-API-Key") == ADMIN_TEST_KEY

    def _is_cross_site_request(self) -> bool:
        if self.server.faults.disable_cross_site_guard:
            return False
        fetch_site = self.headers.get("Sec-Fetch-Site", "")
        if fetch_site:
            return fetch_site.lower() not in {"same-origin", "same-site", "none"}
        origin = self.headers.get("Origin", "")
        return bool(origin) and urlsplit(origin).hostname not in {"127.0.0.1", "localhost"}

    def _has_valid_session(self) -> bool:
        cookie = self.headers.get("Cookie", "")
        csrf = self.headers.get("X-Honua-CSRF", "")
        return SESSION_TEST_COOKIE in cookie and csrf == CSRF_TEST_TOKEN and not self._is_cross_site_request()

    def _handle_health(self) -> None:
        faults = self.server.faults
        if faults.readiness_delay_s > 0:
            time.sleep(faults.readiness_delay_s)
        self._reply_json(faults.readiness_status, {"status": "ready"})

    def _reply_feature_page(self, path: str, params: dict[str, list[str]]) -> None:
        faults = self.server.faults
        rows = range(faults.uncapped_features or min(faults.seed_row_count, 100))
        if "returnCountOnly" in params:
            page = {"count": faults.seed_row_count}
        elif path.startswith("/rest/services/"):
            page = {"features": [{"attributes": {"gid": row}} for row in rows]}
        elif path.startswith("/odata/"):
            page = {"value": [{} for _ in rows]}
        else:
            page = {"type": "FeatureCollection", "features": [{"type": "Feature"} for _ in rows]}
        self._reply_json(200, page)

    def _handle_map(self, params: dict[str, list[str]]) -> None:
        if "FILTER" in params:
            self._handle_filter_xml("/wms")
            return
        reaction = self.server.faults.style_document if "SLD_BODY" in params else ""
        if params["REQUEST"] == ["GetCapabilities"]:
            self._write_response(200, MAP_CAPABILITIES)
        elif reaction == "refuses":
            self._refuse_protocol(400, "the style document is not valid")
        elif reaction == "fails":
            self._refuse_protocol(500, "unhandled server error")
        else:
            redrawn = reaction == "draws" and restyles_the_layer(params["SLD_BODY"][0])
            self._write_response(200, DRAWN_IN_ANOTHER_STYLE if redrawn else self.server.faults.drawn_map)

    def _handle_filter_xml(self, route: str) -> None:
        reaction = self.server.faults.filter_xml_reaction
        if reaction == "accepts":
            self._write_response(200, self.server.faults.drawn_map if route == "/wms" else b"<wfs:FeatureCollection/>")
            return
        if reaction == "fails":
            status, detail = 500, "unhandled server error"
        elif reaction == "early":
            status, detail = 400, "SQL injection attempt detected in query parameter 'FILTER'"
        else:
            status, detail = (200 if route == "/wms" else 400), FILTER_XML_REFUSAL
        if self.server.faults.filter_xml_leak:
            detail = f"{detail} {self.server.faults.filter_xml_leak}"
        body = wms_refusal(detail) if route == "/wms" else wfs_refusal(detail)
        self._write_response(status, body.encode("utf-8"))

    def _handle_wfs_get(self, query: str) -> None:
        if self.server.faults.missing_resources:
            self._refuse_protocol(404, "not found")
            return
        params = parse_qs(query)
        if "FILTER" in params:
            self._handle_filter_xml("/wfs")
            return
        self._write_response(200, WFS_CAPABILITIES)

    def _handle_xml(self, path: str, document: bytes) -> None:
        shape, refusal = XML_ROUTES[path]
        reaction = self.server.faults.xml_reader
        if reaction == "accepts" or (reaction != "refuses everything" and is_readable_xml(document)):
            self._write_response(200, XML_ANSWERS[path])
            return
        if reaction == "stays silent":
            time.sleep(self.server.faults.silence_s)
        status = 500 if reaction == "fails" else 400
        message = "The service value is required." if reaction == "refuses a parameter" else refusal
        self._write_response(status, shape(message).encode("utf-8"))

    def _handle_parser_or_resource_get(self, path: str, query: str) -> None:
        faults = self.server.faults
        if faults.missing_resources or names_an_unknown_layer(path):
            self._refuse_protocol(404, "not found")
            return
        params = parse_qs(query)
        if path.endswith("/wms"):
            self._handle_map(params)
            return
        is_parser = "filter" in params or "$filter" in params or ("where" in params and params["where"] != ["1=1"])
        if is_parser:
            self._reply_parser_error(path, params)
            return
        if faults.fail_500_on_resource:
            self._refuse_protocol(500, "internal error")
            return
        if path.startswith("/ogc/tiles/"):
            self._refuse_protocol(400, "tile zoom out of range")
            return
        self._reply_feature_page(path, params)

    def _parser_detail(self, path: str, params: dict[str, list[str]]) -> str:
        if self.server.faults.early_input_guard:
            return "SQL injection attempt detected in query parameter 'filter'"
        if path == "/wfs":
            return "Invalid WFS XML request body."
        if path.startswith("/ogc/features/collections/7/items"):
            return "Invalid JSON payload."
        if path.startswith("/odata/"):
            return "Expected ')' (position 12)."
        if path.startswith("/rest/services/"):
            where = (params.get("where") or [""])[0]
            return "Filter expression exceeds the maximum nesting depth of 50." if "))" in where else "Expected ')' after expression."
        if "filter" in params:
            return "Invalid CQL filter: Failed to parse CQL2 expression."
        return "invalid syntax"

    def _reply_parser_error(self, path: str = "", params: dict[str, list[str]] | None = None) -> None:
        faults = self.server.faults
        if faults.geoservices_error_code:
            self._reply_json(200, geoservices_refusal(faults.geoservices_error_code, "Filter expression exceeds the maximum nesting depth of 50."))
            return
        if faults.fail_500_on_parser:
            self._refuse_protocol(500, "unhandled server error")
            return
        if faults.leak_npgsql_on_parser:
            self._write_response(400, b"Npgsql.PostgresException: syntax error\n   at Honua.Query in /app/src/Query.cs")
            return
        self._refuse_protocol(400, self._parser_detail(path, params or {}))

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/healthz/ready":
            self._handle_health()
            return
        if parsed.path == "/api/v1/admin/auth/csrf":
            self._reply_with_cookie(200, {"requestToken": CSRF_TEST_TOKEN}, "honua_csrf=ok; Path=/")
            return
        if parsed.path == "/api/v1/admin/connections" and (self._has_valid_api_key() or self.server.faults.allow_unauth_connections):
            self._reply_json(200, {"success": True, "data": []})
            return
        if parsed.path in SIGN_IN_ROUTES.values():
            self._handle_sign_in_route()
            return
        if parsed.path.startswith(("/api/v1/admin/", "/api/v1/console/", "/api/v1/operations/")):
            self._refuse_admin(401, "unauthorized")
            return
        if parsed.path.endswith("/FeatureServer"):
            self._reply_json(200, {"layers": [{"id": FEATURESERVER_LAYER_INDEX}]})
            return
        if parsed.path == "/wfs":
            self._handle_wfs_get(parsed.query)
            return
        self._handle_parser_or_resource_get(parsed.path, parsed.query)

    def _handle_sign_in_route(self) -> None:
        reaction = self.server.faults.sign_in_routes
        if reaction == "are missing":
            self._write_response(404, b"")
        elif reaction == "fail":
            self._refuse_admin(500, "unhandled server error")
        elif reaction == "answer everyone" or (reaction != "refuse everyone" and self._has_valid_api_key()):
            self._reply_json(200, {})
        else:
            detail = "The session has expired." if reaction == "refuse for another reason" else f"{SIGN_IN_REFUSAL} Provide a valid API key in the X-API-Key header."
            self._refuse_admin(401, detail)

    def _send_raw_tcp_to_sink(self) -> None:
        parsed = urlsplit(self.server.faults.sink_url)
        with socket.create_connection((parsed.hostname, parsed.port), timeout=2) as sock:
            sock.sendall(b"\x00\x00\x00\x08\x04\xd2\x16\x2f")

    def _handle_upload_url(self) -> None:
        if not self._has_valid_api_key():
            self._refuse_admin(401, "unauthorized")
            return
        if self.server.faults.trigger_outbound_hit and self.server.faults.sink_url:
            urllib.request.urlopen(f"{self.server.faults.sink_url}/probe", timeout=3).read()
        detail = self.server.faults.upload_url_refusal or (
            "SourceUrl resolves to a private, loopback, or unresolvable network address, which is not allowed."
        )
        self._refuse_admin(400, detail)

    def _handle_connection_test(self) -> None:
        faults = self.server.faults
        if self._is_cross_site_request() and faults.cross_site_returns_400_csrf:
            self._refuse_admin(400, "Browser session requests require same-origin HTTPS, the session's antiforgery cookie and a fresh X-Honua-CSRF token.")
            return
        if not self._is_cross_site_request() and faults.same_origin_returns_400_csrf:
            self._refuse_admin(400, "Browser session requests require same-origin HTTPS, the session's antiforgery cookie and a fresh X-Honua-CSRF token.")
            return
        if not (self._has_valid_api_key() or self._has_valid_session()):
            self._refuse_admin(401, "unauthorized")
            return
        if faults.trigger_raw_tcp_hit and faults.sink_url:
            self._send_raw_tcp_to_sink()
        if faults.connection_test_200_fail:
            self._reply_json(200, {"success": False, "data": {"isSuccessful": False}})
            return
        detail = faults.connection_test_refusal or (
            "Connection host is not in the configured allowlist of permitted database destinations."
        )
        self._reply_json(400, failure(detail))

    def _handle_mcp_post(self) -> None:
        mode = self.server.faults.mcp_response_mode
        if mode == "jsonrpc_auth_denied":
            self._reply_json(200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "auth required", "data": {"code": "permission_denied", "requiresReauthentication": True}}})
            return
        if mode == "mcp_tool_error_auth_denied":
            self._reply_json(200, {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "structuredContent": {"status": "error", "code": "unauthenticated", "requiresReauthentication": True}, "content": [{"type": "text", "text": "auth required"}]}})
            return
        if mode == "mcp_tool_error_non_auth":
            self._reply_json(200, {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "structuredContent": {"status": "error", "code": "invalid_argument"}}})
            return
        if mode == "jsonrpc_result":
            self._reply_json(200, {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "ok"}]}})
            return
        if mode == "jsonrpc_non_auth_error":
            self._reply_json(200, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "invalid params", "data": {"code": "invalid_argument"}}})
            return
        self._reply_json(401, {"jsonrpc": "2.0", "id": None, "error": {
            "code": -32000, "message": "Authentication is required to use the MCP operator surface.",
            "data": {"code": "unauthenticated", "requiresReauthentication": True}}})

    def _handle_session_login(self, raw: bytes) -> None:
        payload = json.loads(raw or b"{}")
        csrf = self.headers.get("X-Honua-CSRF", "")
        if payload.get("password") == ADMIN_TEST_KEY and csrf == CSRF_TEST_TOKEN and not self.server.faults.reject_all_auth:
            self._reply_with_cookie(204, None, f"{SESSION_TEST_COOKIE}; Path=/")
            return
        self._write_response(401, b"")

    def do_POST(self) -> None:  # noqa: N802
        raw = self._read_body()
        path = urlsplit(self.path).path
        if path == "/api/v1/admin/auth/session":
            self._handle_session_login(raw)
            return
        if path == "/api/v1/admin/import/upload-url":
            self._handle_upload_url()
            return
        if path == "/api/v1/admin/connections/test":
            self._handle_connection_test()
            return
        if path == "/mcp":
            self._handle_mcp_post()
            return
        if path in XML_ROUTES:
            self._handle_xml(path, raw)
            return
        if path in {"/wfs", "/ogc/features/collections/7/items"}:
            self._refuse_protocol(404, "not found") if self.server.faults.missing_resources else self._reply_parser_error(path)
            return
        self._refuse_admin(401, "unauthorized")
