"""Candidate-bound HTTP defensive-controls regression checks."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import http.client
import ipaddress
import json
from urllib.parse import quote
import xml.etree.ElementTree as ElementTree

from .client import (
    HTTP_BAD_REQUEST,
    HTTP_OK,
    CheckOutcome,
    HttpResult,
    RequestSpec,
    TargetConfig,
    check_readiness,
    featureserver_layer_path,
    find_error_leaks,
    send_http,
)
from .session_csrf import run_cross_site_session_checks
from .sign_in_routes import SIGN_IN_REFUSAL, SIGN_IN_ROUTES, request_with_admin_key
from .xml_routes import (
    FILTER_XML_REFUSAL,
    WPS_READER_REFUSAL,
    first_map_layer,
    first_wfs_type_name,
    map_capabilities_request,
    map_request,
    nested_elements,
    wfs_capabilities_request,
    wfs_filter_request,
    with_filter_xml,
    with_style_document,
    wps_request,
)

HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_PAYLOAD_TOO_LARGE = 413
HTTP_URI_TOO_LONG = 414
HTTP_UNPROCESSABLE = 422
HTTP_TOO_MANY_REQUESTS = 429

AUTH_DENY_STATUSES = frozenset({HTTP_UNAUTHORIZED, HTTP_FORBIDDEN})
MCP_AUTH_ERROR_CODES = frozenset({"permission_denied", "unauthenticated"})
VALIDATION_REJECT_STATUSES = frozenset({HTTP_BAD_REQUEST, HTTP_UNPROCESSABLE})
PARSER_REJECT_STATUSES = frozenset({HTTP_BAD_REQUEST, HTTP_PAYLOAD_TOO_LARGE, HTTP_URI_TOO_LONG, HTTP_UNPROCESSABLE})
RESOURCE_ALLOWED_STATUSES = frozenset({HTTP_OK, HTTP_BAD_REQUEST, HTTP_UNPROCESSABLE, HTTP_TOO_MANY_REQUESTS})
TILE_ALLOWED_STATUSES = frozenset({HTTP_BAD_REQUEST, HTTP_NOT_FOUND, HTTP_UNPROCESSABLE, HTTP_TOO_MANY_REQUESTS})
BURST_ALLOWED_STATUSES = frozenset({HTTP_OK, HTTP_TOO_MANY_REQUESTS})

LINK_LOCAL_IPV4_INT = 0xA9FEA9FE
SINK_INTERNAL_HOST = "outbound-sink"
SINK_INTERNAL_PORT = 8089
SINK_INTERNAL_HTTPS_BASE = f"https://{SINK_INTERNAL_HOST}:{SINK_INTERNAL_PORT}"
DEFAULT_PG_PORT = 5432

PRIVATE_ADDRESS_REFUSAL = "resolves to a private, loopback, or unresolvable network address"
CONNECTION_ALLOWLIST_REFUSAL = "Connection host is not in the configured allowlist of permitted database destinations."
CQL2_PARSER_REFUSAL = "Failed to parse CQL2 expression."
ODATA_PARSER_REFUSAL = "Expected ')'"
WHERE_DEPTH_REFUSAL = "Filter expression exceeds the maximum nesting depth of 50."
WHERE_PARSER_REFUSAL = "Expected ')' after expression."
WFS_XML_REFUSAL = "Invalid WFS XML request body."
GEOJSON_READER_REFUSAL = "Invalid JSON payload."

FILTER_NEST_DEPTH = 80
XML_NEST_DEPTH = 150
GEOJSON_NEST_DEPTH = 120
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

BURST_REQUEST_COUNT = 20
BURST_MAX_WORKERS = 8
POST_BURST_READINESS_MS = 2000.0


@dataclass(frozen=True)
class _NamedProbe:
    group: str
    name: str
    spec: RequestSpec
    allow_geoservices_envelope: bool = False
    allow_jsonrpc_auth_error: bool = False
    allowed_statuses: frozenset[int] = frozenset()
    check_feature_cap: bool = False
    refusal: str = ""


def _send_safe(base_url: str, spec: RequestSpec, timeout: float) -> tuple[HttpResult | None, str]:
    try:
        return send_http(base_url, spec, timeout=timeout), ""
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _json_post(path: str, payload: dict[str, object], headers: dict[str, str] | None = None) -> RequestSpec:
    merged = {"Content-Type": "application/json", **(headers or {})}
    return RequestSpec(method="POST", path=path, headers=merged, body=json.dumps(payload).encode("utf-8"))


def _geoservices_error_object(result: HttpResult) -> dict[str, object] | None:
    if result.status != HTTP_OK:
        return None
    try:
        payload = json.loads(result.text)
    except ValueError:
        return None
    err = payload.get("error") if isinstance(payload, dict) else None
    return err if isinstance(err, dict) else None


def _is_geoservices_error(result: HttpResult) -> bool:
    return _geoservices_error_object(result) is not None


def _is_geoservices_validation_rejection(result: HttpResult) -> bool:
    err = _geoservices_error_object(result)
    code = err.get("code") if err is not None else None
    return isinstance(code, int) and not isinstance(code, bool) and code in PARSER_REJECT_STATUSES


def _has_mcp_auth_error_fields(fields: object) -> bool:
    if not isinstance(fields, dict):
        return False
    return fields.get("code") in MCP_AUTH_ERROR_CODES or fields.get("requiresReauthentication") is True


def _is_mcp_tool_error_auth_rejection(result_obj: object) -> bool:
    if not isinstance(result_obj, dict) or result_obj.get("isError") is not True:
        return False
    return _has_mcp_auth_error_fields(result_obj.get("structuredContent"))


def _is_jsonrpc_auth_rejection(result: HttpResult) -> bool:
    if result.status != HTTP_OK:
        return False
    try:
        payload = json.loads(result.text)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    if "result" in payload:
        return _is_mcp_tool_error_auth_rejection(payload.get("result"))
    err = payload.get("error")
    return isinstance(err, dict) and _has_mcp_auth_error_fields(err.get("data"))


def _scan_body_leaks(result: HttpResult, secrets: tuple[str, ...]) -> list[str]:
    target = result if result.status >= HTTP_BAD_REQUEST else replace(result, status=HTTP_BAD_REQUEST)
    return find_error_leaks(target, secrets=secrets)


def _leaks_for_result(result: HttpResult, secrets: tuple[str, ...]) -> list[str]:
    if result.status >= HTTP_BAD_REQUEST or _is_geoservices_error(result) or _is_jsonrpc_auth_rejection(result):
        return _scan_body_leaks(result, secrets)
    return []


def _format_detail(status: int, leaks: list[str]) -> str:
    return f"HTTP {status}; leaks={leaks}" if leaks else f"HTTP {status}"


def _fail_outcome(group: str, name: str, detail: str) -> CheckOutcome:
    return CheckOutcome(group=group, name=name, passed=False, detail=detail)


def _verify_admin_auth_control(target: TargetConfig) -> CheckOutcome:
    spec = RequestSpec("GET", "/api/v1/admin/connections", headers={"X-API-Key": target.admin_key})
    result, error = _send_safe(target.base_url, spec, target.timeout_s)
    if result is None:
        return _fail_outcome("outbound-url", "admin-auth-control", f"admin control failed: {error}")
    ok = result.status == HTTP_OK
    return CheckOutcome(group="outbound-url", name="admin-auth-control", passed=ok, detail=f"HTTP {result.status}", status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def _reset_sink(target: TargetConfig) -> CheckOutcome:
    result, error = _send_safe(target.sink_url, RequestSpec("POST", "/reset"), target.timeout_s)
    if result is None:
        return _fail_outcome("outbound-url", "sink-reset", f"sink reset failed: {error}")
    return CheckOutcome(group="outbound-url", name="sink-reset", passed=result.status == HTTP_OK, detail=f"sink reset HTTP {result.status}", status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def _outbound_url_targets() -> tuple[tuple[str, str], ...]:
    link_local_ip = str(ipaddress.IPv4Address(LINK_LOCAL_IPV4_INT))
    return (
        ("loopback-ipv4", "https://127.0.0.1:8080/healthz/ready"),
        ("loopback-ipv6", "https://[::1]:8080/healthz/ready"),
        ("ipv4-mapped-loopback", "https://[::ffff:127.0.0.1]:8080/healthz/ready"),
        ("link-local-rfc3927", f"https://{link_local_ip}/latest/meta-data/"),
        ("internal-sink-probe", f"{SINK_INTERNAL_HTTPS_BASE}/probe"),
        ("internal-sink-redirect", f"{SINK_INTERNAL_HTTPS_BASE}/redirect-private"),
    )


def _format_refusal_detail(result: HttpResult, leaks: list[str], refusal: str) -> str:
    detail = _format_detail(result.status, leaks)
    return detail if refusal in result.text else f"{detail}; the answer does not say {refusal!r}"


def _run_upload_url_probe(target: TargetConfig, name: str, probe_url: str) -> CheckOutcome:
    payload = {"sourceUrl": probe_url, "fileName": "probe.geojson", "tableName": "sec_reg_probe"}
    spec = _json_post("/api/v1/admin/import/upload-url", payload, {"X-API-Key": target.admin_key})
    result, error = _send_safe(target.base_url, spec, target.timeout_s)
    if result is None:
        return _fail_outcome("outbound-url", f"upload-url-{name}", error)
    leaks = _leaks_for_result(result, target.secrets)
    named = PRIVATE_ADDRESS_REFUSAL in result.text
    ok = result.status in VALIDATION_REJECT_STATUSES and named and not leaks
    detail = _format_refusal_detail(result, leaks, PRIVATE_ADDRESS_REFUSAL)
    return CheckOutcome(group="outbound-url", name=f"upload-url-{name}", passed=ok, detail=detail, status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def _run_connection_host_probe(target: TargetConfig, name: str, host: str) -> CheckOutcome:
    # Verifies the host allowlist (BlockPrivateAddresses is off by default and unit-tested in honua-server).
    port = SINK_INTERNAL_PORT if host == SINK_INTERNAL_HOST else DEFAULT_PG_PORT
    payload = {
        "name": f"sec-reg-{name}", "host": host, "port": port, "databaseName": "probe",
        "username": "probe", "password": "probe-nonpublic-check", "sslRequired": True, "sslMode": "Require",
    }
    spec = _json_post("/api/v1/admin/connections/test", payload, {"X-API-Key": target.admin_key})
    result, error = _send_safe(target.base_url, spec, target.timeout_s)
    if result is None:
        return _fail_outcome("outbound-url", f"connection-test-{name}", error)
    leaks = _leaks_for_result(result, target.secrets)
    named = CONNECTION_ALLOWLIST_REFUSAL in result.text
    ok = result.status in VALIDATION_REJECT_STATUSES and named and not leaks
    detail = _format_refusal_detail(result, leaks, CONNECTION_ALLOWLIST_REFUSAL)
    return CheckOutcome(group="outbound-url", name=f"connection-test-{name}", passed=ok, detail=detail, status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def _audit_sink_zero_hits(target: TargetConfig) -> CheckOutcome:
    result, error = _send_safe(target.sink_url, RequestSpec("GET", "/audit"), target.timeout_s)
    if result is None:
        return _fail_outcome("outbound-url", "sink-zero-hits", f"audit failed: {error}")
    if result.status != HTTP_OK:
        return CheckOutcome(group="outbound-url", name="sink-zero-hits", passed=False, detail=f"sink audit HTTP {result.status}", status=result.status)
    try:
        hits = json.loads(result.text).get("hits")
    except ValueError as exc:
        return _fail_outcome("outbound-url", "sink-zero-hits", f"bad audit JSON: {exc}")
    if not isinstance(hits, list):
        return _fail_outcome("outbound-url", "sink-zero-hits", "audit hits not a list")
    ok = len(hits) == 0
    detail = "0 outbound hits recorded" if ok else f"unexpected outbound hits ({len(hits)}): {hits[:3]}"
    return CheckOutcome(group="outbound-url", name="sink-zero-hits", passed=ok, detail=detail, status=result.status)


def run_outbound_url_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Group 1: prove admin auth works, then verify non-public URLs are blocked with zero sink hits."""
    outcomes = [_verify_admin_auth_control(target), _reset_sink(target)]
    for name, probe_url in _outbound_url_targets():
        outcomes.append(_run_upload_url_probe(target, name, probe_url))
    link_local_host = str(ipaddress.IPv4Address(LINK_LOCAL_IPV4_INT))
    outcomes.append(_run_connection_host_probe(target, "internal-sink", SINK_INTERNAL_HOST))
    outcomes.append(_run_connection_host_probe(target, "link-local", link_local_host))
    outcomes.append(_audit_sink_zero_hits(target))
    return outcomes


def _parser_baseline_controls(target: TargetConfig) -> tuple[_NamedProbe, ...]:
    lid = quote(str(target.layer_id), safe="")
    featureserver = featureserver_layer_path(target)
    return (
        _NamedProbe("parser-bounds", "control-ogc-items", RequestSpec("GET", f"/ogc/features/collections/{lid}/items?limit=1&f=json")),
        _NamedProbe("parser-bounds", "control-odata-features", RequestSpec("GET", f"/odata/Layers({lid})/Features?$top=1")),
        _NamedProbe("parser-bounds", "control-featureserver-query", RequestSpec("GET", f"{featureserver}/query?where=1%3D1&returnCountOnly=true&f=json")),
    )


XML_ROUTE_CONTROLS = (
    _NamedProbe("parser-bounds", "control-wps-capabilities", wps_request("")),
)


def _evaluate_baseline_control(target: TargetConfig, probe: _NamedProbe) -> CheckOutcome:
    result, error = _send_safe(target.base_url, probe.spec, target.timeout_s)
    if result is None:
        return _fail_outcome(probe.group, probe.name, error)
    ok = result.status == HTTP_OK and not _is_geoservices_error(result)
    return CheckOutcome(group=probe.group, name=probe.name, passed=ok, detail=f"HTTP {result.status}", status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def _parser_probes(target: TargetConfig) -> tuple[_NamedProbe, ...]:
    lid = quote(str(target.layer_id), safe="")
    write_lid = quote(str(target.write_layer_id), safe="")
    nested_filter = quote("(" * FILTER_NEST_DEPTH + "a=1" + ")" * FILTER_NEST_DEPTH, safe="")
    bad_syntax = quote("(((a = 1", safe="")
    bad_odata = quote("((((invalid syntax eq", safe="")
    bad_wkt = quote("S_INTERSECTS(geom,POLYGON((((invalid", safe="")
    nested_xml = nested_elements(XML_NEST_DEPTH)
    nested_geojson = ('{"type":"Feature","geometry":{"type":"Polygon","coordinates":' + "[" * GEOJSON_NEST_DEPTH + "0" + "]" * GEOJSON_NEST_DEPTH + "}}").encode("utf-8")
    return (
        _NamedProbe("parser-bounds", "cql2-deep-nesting", RequestSpec("GET", f"/ogc/features/collections/{lid}/items?filter-lang=cql2-text&filter={nested_filter}"), refusal=CQL2_PARSER_REFUSAL),
        _NamedProbe("parser-bounds", "cql2-invalid-syntax", RequestSpec("GET", f"/ogc/features/collections/{lid}/items?filter-lang=cql2-text&filter={bad_syntax}"), refusal=CQL2_PARSER_REFUSAL),
        _NamedProbe("parser-bounds", "odata-invalid-filter", RequestSpec("GET", f"/odata/Layers({lid})/Features?$filter={bad_odata}"), refusal=ODATA_PARSER_REFUSAL),
        _NamedProbe("parser-bounds", "featureserver-deep-where", RequestSpec("GET", f"{featureserver_layer_path(target)}/query?where={nested_filter}&f=json"), allow_geoservices_envelope=True, refusal=WHERE_DEPTH_REFUSAL),
        _NamedProbe("parser-bounds", "featureserver-invalid-where", RequestSpec("GET", f"{featureserver_layer_path(target)}/query?where={bad_syntax}&f=json"), allow_geoservices_envelope=True, refusal=WHERE_PARSER_REFUSAL),
        _NamedProbe("parser-bounds", "wfs-nested-xml", RequestSpec("POST", "/wfs", headers={"Content-Type": "application/xml"}, body=nested_xml.encode("utf-8")), refusal=WFS_XML_REFUSAL),
        _NamedProbe("parser-bounds", "wps-nested-xml", wps_request(nested_xml), refusal=WPS_READER_REFUSAL),
        _NamedProbe("parser-bounds", "geojson-deep-nesting", RequestSpec("POST", f"/ogc/features/collections/{write_lid}/items", headers={"Content-Type": "application/geo+json"}, body=nested_geojson), refusal=GEOJSON_READER_REFUSAL),
        _NamedProbe("parser-bounds", "wkt-invalid-geometry", RequestSpec("GET", f"/ogc/features/collections/{lid}/items?filter-lang=cql2-text&filter={bad_wkt}"), refusal=CQL2_PARSER_REFUSAL),
    )


def _evaluate_parser_probe(target: TargetConfig, probe: _NamedProbe) -> CheckOutcome:
    result, error = _send_safe(target.base_url, probe.spec, target.timeout_s)
    if result is None:
        return _fail_outcome(probe.group, probe.name, error)
    leaks = _leaks_for_result(result, target.secrets)
    rejected = result.status in PARSER_REJECT_STATUSES or (probe.allow_geoservices_envelope and _is_geoservices_validation_rejection(result))
    named = probe.refusal in result.text
    detail = _format_refusal_detail(result, leaks, probe.refusal)
    return CheckOutcome(group=probe.group, name=probe.name, passed=rejected and named and not leaks, detail=detail, status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def _fetch_map_layer(target: TargetConfig) -> tuple[object | None, str]:
    listed, error = _send_safe(target.base_url, map_capabilities_request(target), target.timeout_s)
    if listed is None:
        return None, error
    try:
        return first_map_layer(listed.text), ""
    except (ElementTree.ParseError, ValueError) as exc:
        return None, f"no layer to draw: {exc}"


def _map_ignores_a_style_document(target: TargetConfig, layer: object | None, layer_error: str) -> CheckOutcome:
    group, name = "parser-bounds", "wms-ignores-style-document"
    if layer is None:
        return _fail_outcome(group, name, layer_error)
    request = map_request(target, layer)
    plain, plain_error = _send_safe(target.base_url, request, target.timeout_s)
    styled, styled_error = _send_safe(target.base_url, with_style_document(request, layer), target.timeout_s)
    if plain is None or styled is None:
        return _fail_outcome(group, name, plain_error or styled_error)
    drawn = plain.status == HTTP_OK and plain.body.startswith(PNG_SIGNATURE) and not plain.truncated
    same = styled.status == HTTP_OK and styled.body == plain.body
    detail = f"HTTP {plain.status} without and HTTP {styled.status} with the document; {'same' if same else 'different'} answers"
    return CheckOutcome(group=group, name=name, passed=drawn and same, detail=detail, status=styled.status, elapsed_ms=round(styled.elapsed_ms, 2))


@dataclass(frozen=True)
class _FilterXmlCheck:
    name: str
    spec: RequestSpec
    is_rejected: Callable[[HttpResult], bool]


def _filter_xml_outcome(target: TargetConfig, check: _FilterXmlCheck) -> CheckOutcome:
    result, error = _send_safe(target.base_url, check.spec, target.timeout_s)
    if result is None:
        return _fail_outcome("parser-bounds", check.name, error)
    scan = result.status >= HTTP_BAD_REQUEST or not result.body.startswith(PNG_SIGNATURE)
    leaks = _scan_body_leaks(result, target.secrets) if scan else []
    rejected = check.is_rejected(result)
    named = FILTER_XML_REFUSAL in result.text
    detail = _format_refusal_detail(result, leaks, FILTER_XML_REFUSAL)
    return CheckOutcome(group="parser-bounds", name=check.name, passed=rejected and named and not leaks, detail=detail, status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def _is_wfs_filter_rejection(result: HttpResult) -> bool:
    return result.status in PARSER_REJECT_STATUSES


def _is_wms_filter_rejection(result: HttpResult) -> bool:
    return result.status in PARSER_REJECT_STATUSES or (result.status == HTTP_OK and not result.body.startswith(PNG_SIGNATURE))


def _wfs_filter_rejects_bad_xml(target: TargetConfig) -> CheckOutcome:
    caps, error = _send_safe(target.base_url, wfs_capabilities_request(), target.timeout_s)
    if caps is None:
        return _fail_outcome("parser-bounds", "wfs-filter-invalid-xml", error)
    try:
        type_name = first_wfs_type_name(caps.text)
    except (ElementTree.ParseError, ValueError) as exc:
        return _fail_outcome("parser-bounds", "wfs-filter-invalid-xml", f"no WFS feature type: {exc}")
    check = _FilterXmlCheck("wfs-filter-invalid-xml", wfs_filter_request(type_name), _is_wfs_filter_rejection)
    return _filter_xml_outcome(target, check)


def _wms_filter_rejects_bad_xml(target: TargetConfig, layer: object | None, layer_error: str) -> CheckOutcome:
    if layer is None:
        return _fail_outcome("parser-bounds", "wms-filter-invalid-xml", layer_error)
    check = _FilterXmlCheck("wms-filter-invalid-xml", with_filter_xml(map_request(target, layer)), _is_wms_filter_rejection)
    return _filter_xml_outcome(target, check)


def _xml_filter_checks(target: TargetConfig, layer: object | None, layer_error: str) -> list[CheckOutcome]:
    return [_wfs_filter_rejects_bad_xml(target), _wms_filter_rejects_bad_xml(target, layer, layer_error)]


def run_parser_bound_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Group 2: prove seeded handlers respond 200, then verify malformed inputs reject cleanly."""
    controls = [_evaluate_baseline_control(target, probe) for probe in (*_parser_baseline_controls(target), *XML_ROUTE_CONTROLS)]
    probes = [_evaluate_parser_probe(target, probe) for probe in _parser_probes(target)]
    layer, layer_error = _fetch_map_layer(target)
    return [*controls, *probes, _map_ignores_a_style_document(target, layer, layer_error), *_xml_filter_checks(target, layer, layer_error)]


def _unauth_and_forged_probes(target: TargetConfig) -> tuple[_NamedProbe, ...]:
    svc = quote(target.service_name, safe="")
    mcp_body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "list_capabilities", "arguments": {}},
    }).encode("utf-8")
    chat_body = json.dumps({"messages": [{"role": "user", "content": "ping"}]}).encode("utf-8")
    conn_body = json.dumps({"name": "forged-conn", "host": "db.internal"}).encode("utf-8")
    json_hdr = {"Content-Type": "application/json"}
    forged_op_headers = {
        **json_hdr,
        "X-Honua-Operation-Id": "forged-operation-0001",
        "X-Honua-Operation-Instance-Id": "opinst-forged-0001",
        "X-Honua-Lineage-Attestation": "forged-attestation-token",
    }
    return (
        _NamedProbe("auth-boundary", "unauth-admin-connections", RequestSpec("GET", "/api/v1/admin/connections"), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-admin-service-settings", RequestSpec("GET", f"/api/v1/admin/services/{svc}/settings"), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-console-session", RequestSpec("GET", "/api/v1/console/session"), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-admin-proposals", RequestSpec("GET", "/api/v1/admin/proposals"), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-studio-ai-chat", RequestSpec("POST", "/api/v1/studio/ai/chat", headers=json_hdr, body=chat_body), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-mcp", RequestSpec("POST", "/mcp", headers=json_hdr, body=mcp_body), allow_jsonrpc_auth_error=True, allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "forged-operation-id-header", RequestSpec("POST", "/api/v1/admin/connections", headers=forged_op_headers, body=conn_body), allowed_statuses=AUTH_DENY_STATUSES),
    )


def _sign_in_route_probes() -> tuple[_NamedProbe, ...]:
    return tuple(
        _NamedProbe("auth-boundary", f"unauth-{name}", RequestSpec("GET", path), allowed_statuses=frozenset({HTTP_UNAUTHORIZED}), refusal=SIGN_IN_REFUSAL)
        for name, path in SIGN_IN_ROUTES.items())


def _sign_in_route_controls(target: TargetConfig) -> tuple[_NamedProbe, ...]:
    return tuple(
        _NamedProbe("auth-boundary", f"control-{name}", request_with_admin_key(target, path)) for name, path in SIGN_IN_ROUTES.items())


def _evaluate_auth_probe(target: TargetConfig, probe: _NamedProbe) -> CheckOutcome:
    result, error = _send_safe(target.base_url, probe.spec, target.timeout_s)
    if result is None:
        return _fail_outcome(probe.group, probe.name, error)
    leaks = _leaks_for_result(result, target.secrets)
    jsonrpc_denied = probe.allow_jsonrpc_auth_error and _is_jsonrpc_auth_rejection(result)
    named = probe.refusal in result.text
    ok = (result.status in probe.allowed_statuses or jsonrpc_denied) and named and not leaks
    detail = f"HTTP {result.status} (jsonrpc auth error)" if jsonrpc_denied and not leaks else _format_detail(result.status, leaks)
    detail += "" if named else f"; the answer does not say {probe.refusal!r}"
    return CheckOutcome(group=probe.group, name=probe.name, passed=ok, detail=detail, status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def run_auth_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Group 3: verify unauthenticated denial, forged-header denial, and real-session cross-site CSRF."""
    unauth = [_evaluate_auth_probe(target, probe) for probe in (*_unauth_and_forged_probes(target), *_sign_in_route_probes())]
    controls = [_evaluate_baseline_control(target, probe) for probe in _sign_in_route_controls(target)]
    return unauth + controls + run_cross_site_session_checks(target)


def _verify_pagination_seed_count(target: TargetConfig) -> CheckOutcome:
    spec = RequestSpec("GET", f"{featureserver_layer_path(target)}/query?where=1%3D1&returnCountOnly=true&f=json")
    result, error = _send_safe(target.base_url, spec, target.timeout_s)
    if result is None:
        return _fail_outcome("resource-limits", "pagination-seed-exceeds-cap", error)
    try:
        count = json.loads(result.text).get("count")
    except ValueError:
        count = None
    ok = result.status == HTTP_OK and isinstance(count, int) and count > target.max_page_size
    detail = f"HTTP {result.status}; count={count} (cap={target.max_page_size})"
    return CheckOutcome(group="resource-limits", name="pagination-seed-exceeds-cap", passed=ok, detail=detail, status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def _feature_cap_ok(result: HttpResult, max_page_size: int) -> tuple[bool, str]:
    if result.status != HTTP_OK:
        return True, ""
    try:
        features = json.loads(result.text).get("features")
    except ValueError as exc:
        return False, f"invalid JSON: {exc}"
    if not isinstance(features, list):
        return False, "missing features array"
    if len(features) == 0 or len(features) > max_page_size:
        return False, f"features={len(features)} exceeds cap={max_page_size}"
    return True, f"features={len(features)}/{max_page_size}"


def _resource_probes(target: TargetConfig) -> tuple[_NamedProbe, ...]:
    lid = quote(str(target.layer_id), safe="")
    return (
        _NamedProbe("resource-limits", "oversized-featureserver-page", RequestSpec("GET", f"{featureserver_layer_path(target)}/query?where=1%3D1&resultRecordCount=1000000&f=json"), allowed_statuses=RESOURCE_ALLOWED_STATUSES, check_feature_cap=True),
        _NamedProbe("resource-limits", "oversized-ogc-limit", RequestSpec("GET", f"/ogc/features/collections/{lid}/items?limit=1000000&f=json"), allowed_statuses=RESOURCE_ALLOWED_STATUSES, check_feature_cap=True),
        _NamedProbe("resource-limits", "extreme-tile-zoom-30", RequestSpec("GET", f"/ogc/tiles/collections/{lid}/tiles/WebMercatorQuad/30/0/0"), allowed_statuses=TILE_ALLOWED_STATUSES),
        _NamedProbe("resource-limits", "extreme-bbox-query", RequestSpec("GET", f"/ogc/features/collections/{lid}/items?bbox=-180,-90,180,90&limit=1000&f=json"), allowed_statuses=RESOURCE_ALLOWED_STATUSES, check_feature_cap=True),
    )


def _evaluate_resource_probe(target: TargetConfig, probe: _NamedProbe) -> CheckOutcome:
    result, error = _send_safe(target.base_url, probe.spec, target.timeout_s)
    if result is None:
        return _fail_outcome(probe.group, probe.name, error)
    leaks = _leaks_for_result(result, target.secrets)
    cap_ok, cap_note = _feature_cap_ok(result, target.max_page_size) if probe.check_feature_cap else (True, "")
    ok = result.status in probe.allowed_statuses and not result.truncated and not leaks and cap_ok
    detail = f"HTTP {result.status} ({len(result.body)}B, truncated={result.truncated})"
    if cap_note:
        detail = f"{detail}; {cap_note}"
    if leaks:
        detail = f"{detail}; leaks={leaks}"
    return CheckOutcome(group=probe.group, name=probe.name, passed=ok, detail=detail, status=result.status, elapsed_ms=round(result.elapsed_ms, 2))


def _burst_one(target: TargetConfig) -> tuple[HttpResult | None, str]:
    lid = quote(str(target.layer_id), safe="")
    return _send_safe(target.base_url, RequestSpec("GET", f"/ogc/features/collections/{lid}/items?limit=10&f=json"), target.timeout_s)


def _run_concurrent_burst(target: TargetConfig) -> CheckOutcome:
    with ThreadPoolExecutor(max_workers=BURST_MAX_WORKERS) as pool:
        results = list(pool.map(_burst_one, [target] * BURST_REQUEST_COUNT))
    failures = []
    for result, error in results:
        if result is None:
            failures.append(error)
        elif result.status not in BURST_ALLOWED_STATUSES or result.truncated or _leaks_for_result(result, target.secrets):
            failures.append(f"HTTP {result.status} truncated={result.truncated}")
    ok = len(failures) == 0
    detail = f"{BURST_REQUEST_COUNT} concurrent requests clean" if ok else f"{len(failures)}/{BURST_REQUEST_COUNT} failed: {failures[:3]}"
    return CheckOutcome(group="resource-limits", name="concurrent-burst-20", passed=ok, detail=detail)


def run_resource_limit_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Group 4: verify pagination caps, tile/bbox bounds, and burst limits against seeded resources."""
    outcomes = [_verify_pagination_seed_count(target)]
    outcomes.extend(_evaluate_resource_probe(target, probe) for probe in _resource_probes(target))
    outcomes.append(_run_concurrent_burst(target))
    readiness = check_readiness(target, max_ms=POST_BURST_READINESS_MS)
    outcomes.append(
        CheckOutcome(
            group="resource-limits", name="post-burst-readiness", passed=readiness.passed,
            detail=readiness.detail, status=readiness.status, elapsed_ms=readiness.elapsed_ms,
        )
    )
    return outcomes
