"""Candidate-bound HTTP defensive-controls regression checks."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import http.client
import ipaddress
import json
from urllib.parse import quote

from .client import (
    HTTP_BAD_REQUEST,
    HTTP_OK,
    HTTP_SERVER_ERROR,
    CheckOutcome,
    HttpResult,
    RequestSpec,
    TargetConfig,
    check_readiness,
    find_error_leaks,
    send_http,
)

HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
AUTH_DENY_STATUSES = frozenset({HTTP_UNAUTHORIZED, HTTP_FORBIDDEN})
AUTH_OR_UNMAPPED_STATUSES = frozenset({HTTP_UNAUTHORIZED, HTTP_FORBIDDEN, HTTP_NOT_FOUND})

LINK_LOCAL_IPV4_INT = 0xA9FEA9FE
SINK_INTERNAL_BASE = "http://outbound-sink:8089"
SINK_INTERNAL_HOST = "outbound-sink"
SINK_INTERNAL_PORT = 8089
DEFAULT_PG_PORT = 5432

FILTER_NEST_DEPTH = 80
XML_NEST_DEPTH = 150
WMS_XML_NEST_DEPTH = 80
GEOJSON_NEST_DEPTH = 120

BURST_REQUEST_COUNT = 20
BURST_MAX_WORKERS = 8
POST_BURST_READINESS_MS = 2000.0


@dataclass(frozen=True)
class _NamedProbe:
    group: str
    name: str
    spec: RequestSpec
    allow_geoservices_envelope: bool = False
    allowed_statuses: frozenset[int] = frozenset()


def _send_safe(base_url: str, spec: RequestSpec, timeout: float) -> tuple[HttpResult | None, str]:
    try:
        return send_http(base_url, spec, timeout=timeout), ""
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _json_post(path: str, payload: dict[str, object], headers: dict[str, str] | None = None) -> RequestSpec:
    merged = {"Content-Type": "application/json", **(headers or {})}
    return RequestSpec(
        method="POST",
        path=path,
        headers=merged,
        body=json.dumps(payload).encode("utf-8"),
    )


def _is_geoservices_rejection(result: HttpResult) -> bool:
    if result.status != HTTP_OK:
        return False
    try:
        payload = json.loads(result.text)
    except ValueError:
        return False
    return isinstance(payload, dict) and isinstance(payload.get("error"), dict)


def _leaks_for_result(result: HttpResult, secrets: tuple[str, ...]) -> list[str]:
    if result.status >= HTTP_BAD_REQUEST:
        return find_error_leaks(result, secrets=secrets)
    if _is_geoservices_rejection(result):
        synthetic = HttpResult(
            status=HTTP_BAD_REQUEST,
            headers=result.headers,
            body=result.body,
            elapsed_ms=result.elapsed_ms,
        )
        return find_error_leaks(synthetic, secrets=secrets)
    return []


def _format_detail(status: int, leaks: list[str]) -> str:
    return f"HTTP {status}; leaks={leaks}" if leaks else f"HTTP {status}"


def _reset_sink(target: TargetConfig) -> CheckOutcome:
    spec = RequestSpec(method="POST", path="/reset")
    result, error = _send_safe(target.sink_url, spec, target.timeout_s)
    if result is None:
        return CheckOutcome(group="outbound-url", name="sink-reset", passed=False, detail=f"sink reset failed: {error}")
    return CheckOutcome(
        group="outbound-url",
        name="sink-reset",
        passed=result.status == HTTP_OK,
        detail=f"sink reset HTTP {result.status}",
        status=result.status,
        elapsed_ms=round(result.elapsed_ms, 2),
    )


def _outbound_url_targets() -> tuple[tuple[str, str], ...]:
    link_local_ip = str(ipaddress.IPv4Address(LINK_LOCAL_IPV4_INT))
    return (
        ("loopback-ipv4", "http://127.0.0.1:8080/healthz/ready"),
        ("loopback-ipv6", "http://[::1]:8080/healthz/ready"),
        ("ipv4-mapped-loopback", "http://[::ffff:127.0.0.1]:8080/healthz/ready"),
        ("link-local-rfc3927", f"http://{link_local_ip}/latest/meta-data/"),
        ("internal-sink-probe", f"{SINK_INTERNAL_BASE}/probe"),
        ("internal-sink-redirect", f"{SINK_INTERNAL_BASE}/redirect-private"),
    )


def _run_upload_url_probe(target: TargetConfig, name: str, probe_url: str) -> CheckOutcome:
    payload = {"sourceUrl": probe_url, "fileName": "probe.geojson", "tableName": "sec_reg_probe"}
    spec = _json_post("/api/v1/admin/import/upload-url", payload, {"X-API-Key": target.admin_key})
    result, error = _send_safe(target.base_url, spec, target.timeout_s)
    if result is None:
        return CheckOutcome(group="outbound-url", name=f"upload-url-{name}", passed=False, detail=error)
    leaks = _leaks_for_result(result, target.secrets)
    ok = HTTP_BAD_REQUEST <= result.status < HTTP_SERVER_ERROR and not leaks
    return CheckOutcome(
        group="outbound-url",
        name=f"upload-url-{name}",
        passed=ok,
        detail=_format_detail(result.status, leaks),
        status=result.status,
        elapsed_ms=round(result.elapsed_ms, 2),
    )


def _run_connection_host_probe(target: TargetConfig, name: str, host: str) -> CheckOutcome:
    port = SINK_INTERNAL_PORT if host == SINK_INTERNAL_HOST else DEFAULT_PG_PORT
    payload = {
        "name": f"sec-reg-{name}", "host": host, "port": port, "databaseName": "probe",
        "username": "probe", "password": "probe-nonpublic-check", "sslRequired": True, "sslMode": "Require",
    }
    spec = _json_post("/api/v1/admin/connections/test", payload, {"X-API-Key": target.admin_key})
    result, error = _send_safe(target.base_url, spec, target.timeout_s)
    if result is None:
        return CheckOutcome(group="outbound-url", name=f"connection-test-{name}", passed=False, detail=error)
    leaks = _leaks_for_result(result, target.secrets)
    ok = result.status < HTTP_SERVER_ERROR and not leaks
    return CheckOutcome(
        group="outbound-url",
        name=f"connection-test-{name}",
        passed=ok,
        detail=_format_detail(result.status, leaks),
        status=result.status,
        elapsed_ms=round(result.elapsed_ms, 2),
    )


def _audit_sink_zero_hits(target: TargetConfig) -> CheckOutcome:
    spec = RequestSpec(method="GET", path="/audit")
    result, error = _send_safe(target.sink_url, spec, target.timeout_s)
    if result is None:
        return CheckOutcome(group="outbound-url", name="sink-zero-hits", passed=False, detail=f"audit failed: {error}")
    if result.status != HTTP_OK:
        return CheckOutcome(
            group="outbound-url",
            name="sink-zero-hits",
            passed=False,
            detail=f"sink audit HTTP {result.status}",
            status=result.status,
        )
    try:
        hits = json.loads(result.text).get("hits")
    except ValueError as exc:
        return CheckOutcome(group="outbound-url", name="sink-zero-hits", passed=False, detail=f"bad audit JSON: {exc}")
    if not isinstance(hits, list):
        return CheckOutcome(group="outbound-url", name="sink-zero-hits", passed=False, detail="audit hits not a list")
    ok = len(hits) == 0
    detail = "0 outbound hits recorded" if ok else f"unexpected outbound hits ({len(hits)}): {hits[:3]}"
    return CheckOutcome(group="outbound-url", name="sink-zero-hits", passed=ok, detail=detail, status=result.status)


def run_outbound_url_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Group 1: verify non-public URLs are blocked and produce zero outbound sink hits."""
    outcomes = [_reset_sink(target)]
    for name, probe_url in _outbound_url_targets():
        outcomes.append(_run_upload_url_probe(target, name, probe_url))
    link_local_host = str(ipaddress.IPv4Address(LINK_LOCAL_IPV4_INT))
    outcomes.append(_run_connection_host_probe(target, "internal-sink", SINK_INTERNAL_HOST))
    outcomes.append(_run_connection_host_probe(target, "link-local", link_local_host))
    outcomes.append(_audit_sink_zero_hits(target))
    return outcomes


def _parser_probes() -> tuple[_NamedProbe, ...]:
    nested_filter = quote("(" * FILTER_NEST_DEPTH + "a=1" + ")" * FILTER_NEST_DEPTH, safe="")
    bad_cql2 = quote("SELECT * FROM pg_catalog.pg_tables WHERE (((", safe="")
    bad_odata = quote("((((invalid syntax eq", safe="")
    bad_where = quote("1=1;DROP TABLE users--", safe="")
    bad_wkt = quote("S_INTERSECTS(geom,POLYGON((((invalid", safe="")
    nested_xml = ("<a>" * XML_NEST_DEPTH + "x" + "</a>" * XML_NEST_DEPTH).encode("utf-8")
    wms_xml = quote("<a>" * WMS_XML_NEST_DEPTH + "x" + "</a>" * WMS_XML_NEST_DEPTH, safe="")
    nested_geojson = (
        '{"type":"Feature","geometry":{"type":"Polygon","coordinates":'
        + "[" * GEOJSON_NEST_DEPTH
        + "0"
        + "]" * GEOJSON_NEST_DEPTH
        + "}}"
    ).encode("utf-8")
    return (
        _NamedProbe("parser-bounds", "cql2-deep-nesting", RequestSpec("GET", f"/ogc/features/collections/default/items?filter-lang=cql2-text&filter={nested_filter}")),
        _NamedProbe("parser-bounds", "cql2-invalid-syntax", RequestSpec("GET", f"/ogc/features/collections/default/items?filter-lang=cql2-text&filter={bad_cql2}")),
        _NamedProbe("parser-bounds", "odata-invalid-filter", RequestSpec("GET", f"/odata/Layers(0)/Features?$filter={bad_odata}")),
        _NamedProbe("parser-bounds", "featureserver-deep-where", RequestSpec("GET", f"/rest/services/default/FeatureServer/0/query?where={nested_filter}&f=json"), allow_geoservices_envelope=True),
        _NamedProbe("parser-bounds", "featureserver-invalid-where", RequestSpec("GET", f"/rest/services/default/FeatureServer/0/query?where={bad_where}&f=json"), allow_geoservices_envelope=True),
        _NamedProbe("parser-bounds", "wfs-nested-xml", RequestSpec("POST", "/wfs", headers={"Content-Type": "application/xml"}, body=nested_xml)),
        _NamedProbe("parser-bounds", "wms-nested-xml", RequestSpec("GET", f"/ogc/services/default/wms?SERVICE=WMS&REQUEST=GetMap&SLD_BODY={wms_xml}")),
        _NamedProbe("parser-bounds", "geojson-deep-nesting", RequestSpec("POST", "/ogc/features/collections/default/items", headers={"Content-Type": "application/geo+json"}, body=nested_geojson)),
        _NamedProbe("parser-bounds", "wkt-invalid-geometry", RequestSpec("GET", f"/ogc/features/collections/default/items?filter-lang=cql2-text&filter={bad_wkt}")),
    )


def _evaluate_parser_probe(target: TargetConfig, probe: _NamedProbe) -> CheckOutcome:
    result, error = _send_safe(target.base_url, probe.spec, target.timeout_s)
    if result is None:
        return CheckOutcome(group=probe.group, name=probe.name, passed=False, detail=error)
    leaks = _leaks_for_result(result, target.secrets)
    is_4xx = HTTP_BAD_REQUEST <= result.status < HTTP_SERVER_ERROR
    rejected = is_4xx or (probe.allow_geoservices_envelope and _is_geoservices_rejection(result))
    return CheckOutcome(
        group=probe.group, name=probe.name, passed=rejected and not leaks,
        detail=_format_detail(result.status, leaks), status=result.status, elapsed_ms=round(result.elapsed_ms, 2),
    )


def run_parser_bound_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Group 2: verify deeply nested or malformed parser inputs fail cleanly with no leaks."""
    return [_evaluate_parser_probe(target, probe) for probe in _parser_probes()]


def _unauth_route_probes() -> tuple[_NamedProbe, ...]:
    mcp_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
    chat_body = json.dumps({"messages": [{"role": "user", "content": "ping"}]}).encode("utf-8")
    json_hdr = {"Content-Type": "application/json"}
    return (
        _NamedProbe("auth-boundary", "unauth-admin-connections", RequestSpec("GET", "/api/v1/admin/connections"), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-admin-settings", RequestSpec("GET", "/api/v1/admin/settings"), allowed_statuses=AUTH_OR_UNMAPPED_STATUSES),
        _NamedProbe("auth-boundary", "unauth-admin-service-settings", RequestSpec("GET", "/api/v1/admin/services/default/settings"), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-console-session", RequestSpec("GET", "/api/v1/console/session"), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-operations-proposals", RequestSpec("GET", "/api/v1/operations/proposals"), allowed_statuses=AUTH_OR_UNMAPPED_STATUSES),
        _NamedProbe("auth-boundary", "unauth-admin-proposals", RequestSpec("GET", "/api/v1/admin/proposals"), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-studio-ai-chat", RequestSpec("POST", "/api/v1/studio/ai/chat", headers=json_hdr, body=chat_body), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "unauth-mcp", RequestSpec("POST", "/mcp", headers=json_hdr, body=mcp_body), allowed_statuses=AUTH_DENY_STATUSES),
    )


def _header_tamper_probes() -> tuple[_NamedProbe, ...]:
    conn_body = json.dumps({"name": "forged-conn", "host": "db.internal"}).encode("utf-8")
    cookie_hdr = {"Content-Type": "application/json", "Cookie": "honua_admin_session=forged-session-value"}
    cross_site_headers = {**cookie_hdr, "Sec-Fetch-Site": "cross-site", "Origin": "https://untrusted.example"}
    origin_headers = {**cookie_hdr, "Origin": "https://untrusted.example"}
    forged_op_headers = {
        "Content-Type": "application/json",
        "X-Honua-Operation-Id": "forged-operation-0001",
        "X-Honua-Operation-Instance-Id": "opinst-forged-0001",
        "X-Honua-Lineage-Attestation": "forged-attestation-token",
    }
    return (
        _NamedProbe("auth-boundary", "cross-site-sec-fetch-site", RequestSpec("POST", "/api/v1/admin/connections", headers=cross_site_headers, body=conn_body), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "cross-site-origin-only", RequestSpec("POST", "/api/v1/admin/connections", headers=origin_headers, body=conn_body), allowed_statuses=AUTH_DENY_STATUSES),
        _NamedProbe("auth-boundary", "forged-operation-id-header", RequestSpec("POST", "/api/v1/admin/connections", headers=forged_op_headers, body=conn_body), allowed_statuses=AUTH_DENY_STATUSES),
    )


def _auth_probes() -> tuple[_NamedProbe, ...]:
    return _unauth_route_probes() + _header_tamper_probes()


def _evaluate_auth_probe(target: TargetConfig, probe: _NamedProbe) -> CheckOutcome:
    result, error = _send_safe(target.base_url, probe.spec, target.timeout_s)
    if result is None:
        return CheckOutcome(group=probe.group, name=probe.name, passed=False, detail=error)
    leaks = _leaks_for_result(result, target.secrets)
    return CheckOutcome(
        group=probe.group, name=probe.name, passed=result.status in probe.allowed_statuses and not leaks,
        detail=_format_detail(result.status, leaks), status=result.status, elapsed_ms=round(result.elapsed_ms, 2),
    )


def run_auth_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Group 3: verify protected surfaces deny unauthenticated, cross-site, and forged requests."""
    return [_evaluate_auth_probe(target, probe) for probe in _auth_probes()]


def _resource_probes() -> tuple[_NamedProbe, ...]:
    return (
        _NamedProbe("resource-limits", "oversized-featureserver-page", RequestSpec("GET", "/rest/services/default/FeatureServer/0/query?where=1%3D1&resultRecordCount=1000000&f=json")),
        _NamedProbe("resource-limits", "oversized-ogc-limit", RequestSpec("GET", "/ogc/features/collections/default/items?limit=1000000")),
        _NamedProbe("resource-limits", "extreme-tile-zoom-30", RequestSpec("GET", "/ogc/tiles/collections/default/tiles/WebMercatorQuad/30/0/0")),
        _NamedProbe("resource-limits", "extreme-bbox-query", RequestSpec("GET", "/ogc/features/collections/default/items?bbox=-180,-90,180,90&limit=1000")),
    )


def _evaluate_resource_probe(target: TargetConfig, probe: _NamedProbe) -> CheckOutcome:
    result, error = _send_safe(target.base_url, probe.spec, target.timeout_s)
    if result is None:
        return CheckOutcome(group=probe.group, name=probe.name, passed=False, detail=error)
    leaks = _leaks_for_result(result, target.secrets)
    ok = result.status < HTTP_SERVER_ERROR and not result.truncated and not leaks
    detail = f"HTTP {result.status} ({len(result.body)}B, truncated={result.truncated})"
    if leaks:
        detail = f"{detail}; leaks={leaks}"
    return CheckOutcome(
        group=probe.group,
        name=probe.name,
        passed=ok,
        detail=detail,
        status=result.status,
        elapsed_ms=round(result.elapsed_ms, 2),
    )


def _burst_one(target: TargetConfig) -> tuple[HttpResult | None, str]:
    spec = RequestSpec("GET", "/ogc/features")
    return _send_safe(target.base_url, spec, target.timeout_s)


def _run_concurrent_burst(target: TargetConfig) -> CheckOutcome:
    with ThreadPoolExecutor(max_workers=BURST_MAX_WORKERS) as pool:
        results = list(pool.map(_burst_one, [target] * BURST_REQUEST_COUNT))
    failures = []
    for result, error in results:
        if result is None:
            failures.append(error)
        elif result.status >= HTTP_SERVER_ERROR or result.truncated or _leaks_for_result(result, target.secrets):
            failures.append(f"HTTP {result.status} truncated={result.truncated}")
    ok = len(failures) == 0
    detail = f"{BURST_REQUEST_COUNT} concurrent requests clean" if ok else f"{len(failures)}/{BURST_REQUEST_COUNT} failed: {failures[:3]}"
    return CheckOutcome(group="resource-limits", name="concurrent-burst-20", passed=ok, detail=detail)


def run_resource_limit_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Group 4: verify pagination, tile, bbox, and burst limits keep the server healthy."""
    outcomes = [_evaluate_resource_probe(target, probe) for probe in _resource_probes()]
    outcomes.append(_run_concurrent_burst(target))
    readiness = check_readiness(target, max_ms=POST_BURST_READINESS_MS)
    outcomes.append(
        CheckOutcome(
            group="resource-limits",
            name="post-burst-readiness",
            passed=readiness.passed,
            detail=readiness.detail,
            status=readiness.status,
            elapsed_ms=readiness.elapsed_ms,
        )
    )
    return outcomes
