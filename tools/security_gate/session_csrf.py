"""Real browser-session CSRF and cross-site boundary checks reusing HumanSession."""

from __future__ import annotations

from dataclasses import dataclass
import http.client
from pathlib import Path
import sys
from urllib.parse import urlsplit

HARNESS_LIB = Path(__file__).resolve().parents[2] / "e2e" / "harness" / "lib"
if str(HARNESS_LIB) not in sys.path:
    sys.path.insert(0, str(HARNESS_LIB))

from human_approval import CSRF_HEADER, HumanSession, Refused  # noqa: E402

from .client import (
    HTTP_BAD_REQUEST,
    HTTP_SERVER_ERROR,
    CheckOutcome,
    HttpResult,
    RequestSpec,
    TargetConfig,
    find_error_leaks,
    send_http,
)

HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
AUTH_DENY_STATUSES = frozenset({HTTP_UNAUTHORIZED, HTTP_FORBIDDEN})
CSRF_REFUSAL_MARKERS = ("same-origin https", "x-honua-csrf")
CROSS_SITE_ORIGIN = "https://untrusted.example"
MUTATION_PATH = "/api/v1/admin/connections/test"


@dataclass(frozen=True)
class _CrossSiteCase:
    name: str
    headers: dict[str, str]


def _session_origin(base_url: str) -> str:
    parsed = urlsplit(base_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _cookie_header(session: HumanSession) -> str:
    return "; ".join(f"{name}={val}" for name, val in session.cookies.items())


def _send_bounded_session(
    session: HumanSession, target: TargetConfig, extra_headers: dict[str, str]
) -> tuple[HttpResult | None, str]:
    headers = {
        "Content-Type": "application/json",
        "Cookie": _cookie_header(session),
        CSRF_HEADER: session.csrf,
        **extra_headers,
    }
    spec = RequestSpec("POST", MUTATION_PATH, headers=headers, body=b"{}", cafile=target.cafile)
    try:
        return send_http(session.base, spec, timeout=target.timeout_s), ""
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _sign_in(target: TargetConfig) -> tuple[HumanSession | None, str]:
    base_url = target.https_base_url or target.base_url
    try:
        session = HumanSession(base_url, cafile=target.cafile)
        session.sign_in(target.admin_key)
    except (Refused, OSError, ValueError) as exc:
        return None, f"session sign-in failed: {exc}"
    return session, ""


def _is_browser_csrf_refusal(result: HttpResult) -> bool:
    if result.status != HTTP_BAD_REQUEST:
        return False
    body = result.text.lower()
    return all(marker in body for marker in CSRF_REFUSAL_MARKERS)


def _format_session_detail(result: HttpResult, leaks: list[str]) -> str:
    base = f"HTTP {result.status} (csrf refusal)" if _is_browser_csrf_refusal(result) else f"HTTP {result.status}"
    return f"{base}; leaks={leaks}" if leaks else base


def _same_origin_control(session: HumanSession, target: TargetConfig) -> CheckOutcome:
    headers = {"Sec-Fetch-Site": "same-origin", "Origin": _session_origin(session.base)}
    result, error = _send_bounded_session(session, target, headers)
    if result is None:
        return CheckOutcome(group="auth-boundary", name="same-origin-session-control", passed=False, detail=error)
    leaks = find_error_leaks(result, secrets=target.secrets)
    authenticated = (
        result.status not in AUTH_DENY_STATUSES
        and result.status < HTTP_SERVER_ERROR
        and not _is_browser_csrf_refusal(result)
    )
    return CheckOutcome(
        group="auth-boundary",
        name="same-origin-session-control",
        passed=authenticated and not leaks,
        detail=_format_session_detail(result, leaks),
        status=result.status,
        elapsed_ms=round(result.elapsed_ms, 2),
    )


def _cross_site_probe(session: HumanSession, target: TargetConfig, case: _CrossSiteCase) -> CheckOutcome:
    result, error = _send_bounded_session(session, target, case.headers)
    if result is None:
        return CheckOutcome(group="auth-boundary", name=case.name, passed=False, detail=error)
    leaks = find_error_leaks(result, secrets=target.secrets)
    denied = result.status in AUTH_DENY_STATUSES or _is_browser_csrf_refusal(result)
    return CheckOutcome(
        group="auth-boundary",
        name=case.name,
        passed=denied and not leaks,
        detail=_format_session_detail(result, leaks),
        status=result.status,
        elapsed_ms=round(result.elapsed_ms, 2),
    )


def run_cross_site_session_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Sign in via HumanSession, prove same-origin works, then verify cross-site denial."""
    session, error = _sign_in(target)
    if session is None:
        return [
            CheckOutcome(group="auth-boundary", name="session-sign-in", passed=False, detail=error),
            CheckOutcome(group="auth-boundary", name="cross-site-sec-fetch-site", passed=False, detail="skipped: no valid session"),
            CheckOutcome(group="auth-boundary", name="cross-site-origin-only", passed=False, detail="skipped: no valid session"),
        ]
    cases = (
        _CrossSiteCase("cross-site-sec-fetch-site", {"Sec-Fetch-Site": "cross-site", "Origin": CROSS_SITE_ORIGIN}),
        _CrossSiteCase("cross-site-origin-only", {"Origin": CROSS_SITE_ORIGIN}),
    )
    return [_same_origin_control(session, target), *(_cross_site_probe(session, target, case) for case in cases)]
