"""Real browser-session CSRF and cross-site boundary checks."""

from __future__ import annotations

from dataclasses import dataclass
import http.client
from http.cookies import SimpleCookie
import json
from urllib.parse import urlsplit

from .client import (
    HTTP_OK,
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
HTTP_MULTIPLE_CHOICES = 300
AUTH_DENY_STATUSES = frozenset({HTTP_UNAUTHORIZED, HTTP_FORBIDDEN})
CSRF_HEADER = "X-Honua-CSRF"
SESSION_COOKIE = "honua_admin_session"
CROSS_SITE_ORIGIN = "https://untrusted.example"
MUTATION_PATH = "/api/v1/admin/connections/test"


@dataclass(frozen=True)
class _CrossSiteCase:
    name: str
    headers: dict[str, str]


def _apply_cookie_header(cookies: dict[str, str], header: str) -> None:
    jar = SimpleCookie()
    jar.load(header)
    for name, morsel in jar.items():
        if morsel.value:
            cookies[name] = morsel.value
        else:
            cookies.pop(name, None)


@dataclass
class _BrowserSession:
    base_url: str
    cafile: str | None
    cookies: dict[str, str]
    csrf_token: str = ""

    def cookie_header(self) -> str:
        return "; ".join(f"{name}={val}" for name, val in self.cookies.items())

    def keep_cookies(self, set_cookies: tuple[str, ...]) -> None:
        for header in set_cookies:
            _apply_cookie_header(self.cookies, header)


def _session_origin(base_url: str) -> str:
    parsed = urlsplit(base_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _send_session(session: _BrowserSession, spec: RequestSpec, timeout: float) -> tuple[HttpResult | None, str]:
    headers = dict(spec.headers)
    if session.cookies:
        headers["Cookie"] = session.cookie_header()
    scoped = RequestSpec(
        method=spec.method,
        path=spec.path,
        headers=headers,
        body=spec.body,
        cafile=session.cafile,
    )
    try:
        result = send_http(session.base_url, scoped, timeout=timeout)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    session.keep_cookies(result.set_cookies)
    return result, ""


def _fetch_csrf(session: _BrowserSession, timeout: float) -> tuple[bool, str]:
    result, error = _send_session(session, RequestSpec("GET", "/api/v1/admin/auth/csrf"), timeout)
    if result is None:
        return False, f"csrf request failed: {error}"
    if result.status != HTTP_OK:
        return False, f"csrf endpoint returned HTTP {result.status}"
    try:
        token = (json.loads(result.text) or {}).get("requestToken", "")
    except ValueError:
        token = ""
    if not token:
        return False, "csrf endpoint returned no requestToken"
    session.csrf_token = str(token)
    return True, ""


def _sign_in_session(target: TargetConfig) -> tuple[_BrowserSession | None, str]:
    base_url = target.https_base_url or target.base_url
    session = _BrowserSession(base_url=base_url, cafile=target.cafile, cookies={})
    ok, error = _fetch_csrf(session, target.timeout_s)
    if not ok:
        return None, error
    login_spec = RequestSpec(
        method="POST",
        path="/api/v1/admin/auth/session",
        headers={"Content-Type": "application/json", CSRF_HEADER: session.csrf_token},
        body=json.dumps({"password": target.admin_key}).encode("utf-8"),
    )
    result, error = _send_session(session, login_spec, target.timeout_s)
    if result is None:
        return None, f"session sign-in failed: {error}"
    if result.status >= HTTP_MULTIPLE_CHOICES or SESSION_COOKIE not in session.cookies:
        return None, f"session sign-in rejected (HTTP {result.status}, has_cookie={SESSION_COOKIE in session.cookies})"
    ok, error = _fetch_csrf(session, target.timeout_s)
    return (session, "") if ok else (None, error)


def _same_origin_control(session: _BrowserSession, target: TargetConfig) -> CheckOutcome:
    headers = {
        "Content-Type": "application/json",
        CSRF_HEADER: session.csrf_token,
        "Sec-Fetch-Site": "same-origin",
        "Origin": _session_origin(session.base_url),
    }
    spec = RequestSpec("POST", MUTATION_PATH, headers=headers, body=b"{}")
    result, error = _send_session(session, spec, target.timeout_s)
    if result is None:
        return CheckOutcome(group="auth-boundary", name="same-origin-session-control", passed=False, detail=error)
    leaks = find_error_leaks(result, secrets=target.secrets)
    authenticated = result.status not in AUTH_DENY_STATUSES and result.status < HTTP_SERVER_ERROR
    ok = authenticated and not leaks
    detail = f"HTTP {result.status}; leaks={leaks}" if leaks else f"HTTP {result.status}"
    return CheckOutcome(
        group="auth-boundary",
        name="same-origin-session-control",
        passed=ok,
        detail=detail,
        status=result.status,
        elapsed_ms=round(result.elapsed_ms, 2),
    )


def _cross_site_probe(session: _BrowserSession, target: TargetConfig, case: _CrossSiteCase) -> CheckOutcome:
    headers = {"Content-Type": "application/json", CSRF_HEADER: session.csrf_token, **case.headers}
    spec = RequestSpec("POST", MUTATION_PATH, headers=headers, body=b"{}")
    result, error = _send_session(session, spec, target.timeout_s)
    if result is None:
        return CheckOutcome(group="auth-boundary", name=case.name, passed=False, detail=error)
    leaks = find_error_leaks(result, secrets=target.secrets)
    ok = result.status in AUTH_DENY_STATUSES and not leaks
    detail = f"HTTP {result.status}; leaks={leaks}" if leaks else f"HTTP {result.status}"
    return CheckOutcome(
        group="auth-boundary",
        name=case.name,
        passed=ok,
        detail=detail,
        status=result.status,
        elapsed_ms=round(result.elapsed_ms, 2),
    )


def run_cross_site_session_checks(target: TargetConfig) -> list[CheckOutcome]:
    """Sign in as a real browser session, prove same-origin works, then verify cross-site denial."""
    session, error = _sign_in_session(target)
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
