"""Bounded HTTP client and error-sanitization helpers for security regression checks."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import http.client
import json
import re
import ssl
import time
from urllib.parse import quote, urlsplit

DEFAULT_TIMEOUT_S = 15.0
DEFAULT_READINESS_MS = 5000.0
DEFAULT_MAX_PAGE_SIZE = 100
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MS_PER_SECOND = 1000.0
HTTP_OK = 200
HTTP_BAD_REQUEST = 400
HTTP_SERVER_ERROR = 500
MIN_SECRET_LENGTH = 4

LEAK_MARKERS: tuple[tuple[str, str], ...] = (
    ("npgsql-driver", "Npgsql"),
    ("postgres-exception", "PostgresException"),
    ("pg-catalog", "pg_catalog"),
    ("dotnet-stack-frame", "   at "),
    ("python-traceback", "Traceback ("),
    ("source-path-src", "/src/"),
    ("source-path-app-src", "/app/src/"),
)
DOTNET_EXCEPTION_RE = re.compile(r"\bSystem\.[A-Za-z0-9_.]*Exception\b")


@dataclass(frozen=True)
class TargetConfig:
    """Target server, seeded resource identifiers, and outbound-sink coordinates."""

    base_url: str
    sink_url: str
    admin_key: str
    timeout_s: float = DEFAULT_TIMEOUT_S
    secrets: tuple[str, ...] = ()
    https_base_url: str = ""
    cafile: str | None = None
    service_name: str = "maui-zoning"
    layer_id: str = "2"
    write_layer_id: str = "7"
    featureserver_layer: str = "0"
    max_page_size: int = DEFAULT_MAX_PAGE_SIZE


@dataclass(frozen=True)
class RequestSpec:
    """Single HTTP request specification."""

    method: str
    path: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None
    cafile: str | None = None


@dataclass(frozen=True)
class HttpResult:
    """Bounded HTTP response returned without following redirects."""

    status: int
    headers: dict[str, str]
    body: bytes
    elapsed_ms: float
    truncated: bool = False

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class CheckOutcome:
    """Result of a single defensive-control assertion."""

    group: str
    name: str
    passed: bool
    detail: str
    status: int | None = None
    elapsed_ms: float | None = None


def _open_connection(
    base_url: str, timeout: float, cafile: str | None = None
) -> tuple[http.client.HTTPConnection, str]:
    parsed = urlsplit(base_url)
    host = parsed.hostname
    if not host:
        raise ValueError(f"invalid base URL: {base_url!r}")
    if parsed.scheme == "https":
        ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, parsed.port, timeout=timeout, context=ctx)
    elif parsed.scheme == "http":
        conn = http.client.HTTPConnection(host, parsed.port, timeout=timeout)
    else:
        raise ValueError(f"unsupported URL scheme: {parsed.scheme!r}")
    return conn, parsed.path.rstrip("/")


def _read_bounded(response: http.client.HTTPResponse) -> tuple[bytes, bool]:
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        return raw[:MAX_RESPONSE_BYTES], True
    return raw, False


def send_http(base_url: str, spec: RequestSpec, timeout: float = DEFAULT_TIMEOUT_S) -> HttpResult:
    """Execute one HTTP request without following redirects and cap the response body."""
    conn, prefix = _open_connection(base_url, timeout, spec.cafile)
    target_path = f"{prefix}{spec.path}" if spec.path.startswith("/") else f"{prefix}/{spec.path}"
    started = time.perf_counter()
    try:
        conn.request(spec.method.upper(), target_path, body=spec.body, headers=dict(spec.headers))
        response = conn.getresponse()
        body, truncated = _read_bounded(response)
        elapsed_ms = (time.perf_counter() - started) * MS_PER_SECOND
        raw_headers = response.getheaders()
        headers = {key.lower(): value for key, value in raw_headers}
        return HttpResult(
            status=response.status,
            headers=headers,
            body=body,
            elapsed_ms=elapsed_ms,
            truncated=truncated,
        )
    finally:
        conn.close()


def _secret_leaked(body_text: str, secrets: tuple[str, ...]) -> bool:
    for secret in secrets:
        if len(secret) >= MIN_SECRET_LENGTH and secret in body_text:
            return True
    return False


def geoservices_error_object(result: HttpResult) -> dict[str, object] | None:
    """Return the GeoServices error object from an HTTP 200 JSON error envelope, or None."""
    if result.status != HTTP_OK:
        return None
    try:
        payload = json.loads(result.text)
    except ValueError:
        return None
    err = payload.get("error") if isinstance(payload, dict) else None
    return err if isinstance(err, dict) else None


def find_error_leaks(result: HttpResult, secrets: tuple[str, ...] = ()) -> list[str]:
    """Inspect 4xx/5xx bodies for internal driver, stack trace, path, or secret leaks."""
    if result.status < HTTP_BAD_REQUEST:
        return []
    body_text = result.text
    leaks = [label for label, marker in LEAK_MARKERS if marker in body_text]
    if DOTNET_EXCEPTION_RE.search(body_text):
        leaks.append("dotnet-system-exception")
    if _secret_leaked(body_text, secrets):
        leaks.append("echoed-secret")
    return leaks


def check_readiness(target: TargetConfig, max_ms: float = DEFAULT_READINESS_MS) -> CheckOutcome:
    """Verify GET /healthz/ready returns HTTP 200 within the latency budget."""
    spec = RequestSpec(method="GET", path="/healthz/ready")
    try:
        result = send_http(target.base_url, spec, timeout=target.timeout_s)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return CheckOutcome(
            group="readiness",
            name="healthz-ready",
            passed=False,
            detail=f"readiness request failed: {type(exc).__name__}: {exc}",
        )
    elapsed = round(result.elapsed_ms, 2)
    ok = result.status == HTTP_OK and result.elapsed_ms <= max_ms
    detail = f"HTTP {result.status} in {elapsed}ms (budget {max_ms:.0f}ms)"
    return CheckOutcome(
        group="readiness",
        name="healthz-ready",
        passed=ok,
        detail=detail,
        status=result.status,
        elapsed_ms=elapsed,
    )


def featureserver_layer_path(target: TargetConfig) -> str:
    """FeatureServer routes take the layer's index within its service, not the storage id OGC and OData use."""
    svc = quote(target.service_name, safe="")
    return f"/rest/services/{svc}/FeatureServer/{quote(target.featureserver_layer, safe='')}"


def resolve_featureserver_layer(target: TargetConfig) -> TargetConfig:
    """Read the seeded service's single FeatureServer layer index from its metadata."""
    svc = quote(target.service_name, safe="")
    result = send_http(target.base_url, RequestSpec("GET", f"/rest/services/{svc}/FeatureServer?f=json"), target.timeout_s)
    try:
        layers = json.loads(result.body).get("layers") if result.status == 200 else None
    except (ValueError, AttributeError):
        layers = None
    single = layers[0] if isinstance(layers, list) and len(layers) == 1 else None
    if not isinstance(single, dict) or type(single.get("id")) is not int:
        raise RuntimeError(f"FeatureServer metadata for {target.service_name} does not list exactly one layer (HTTP {result.status})")
    return replace(target, featureserver_layer=str(single["id"]))
