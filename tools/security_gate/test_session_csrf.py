"""Direct unit and fail-closed tests for tools/security_gate/session_csrf.py."""

from types import SimpleNamespace
from unittest.mock import patch

from security_gate import session_csrf
from security_gate.client import HttpResult, TargetConfig


def _target() -> TargetConfig:
    return TargetConfig(
        base_url="https://api.example.invalid",
        sink_url="https://sink.example.invalid",
        https_base_url="https://api.example.invalid",
        admin_key="admin-key-fixture",
        secrets=("super-secret-value",),
    )


def _session() -> SimpleNamespace:
    return SimpleNamespace(
        base="https://api.example.invalid",
        cookies={"honua_session": "tok"},
        csrf="csrf-value",
    )


def _http(status: int, body: str = "") -> HttpResult:
    return HttpResult(status=status, headers={}, body=body.encode("utf-8"), elapsed_ms=12.5)


def test_is_browser_csrf_refusal_requires_400_and_both_markers():
    assert session_csrf._is_browser_csrf_refusal(_http(400, "Requires Same-Origin HTTPS and X-Honua-CSRF header"))
    assert not session_csrf._is_browser_csrf_refusal(_http(400, "missing csrf header only"))
    assert not session_csrf._is_browser_csrf_refusal(_http(403, "same-origin https x-honua-csrf"))
    assert not session_csrf._is_browser_csrf_refusal(_http(500, "same-origin https x-honua-csrf"))


def test_sign_in_failure_fails_closed_for_all_three_checks():
    target = _target()
    with patch.object(session_csrf, "_sign_in", return_value=(None, "session sign-in failed: refused")):
        outcomes = session_csrf.run_cross_site_session_checks(target)
    assert [o.name for o in outcomes] == [
        "session-sign-in",
        "cross-site-sec-fetch-site",
        "cross-site-origin-only",
    ]
    assert all(not o.passed for o in outcomes)


def test_cross_site_checks_pass_when_same_origin_allowed_and_cross_site_denied():
    target = _target()
    session = _session()
    responses = [
        _http(200, '{"ok":true}'),
        _http(403, "forbidden"),
        _http(400, "same-origin https required with x-honua-csrf"),
    ]
    with patch.object(session_csrf, "_sign_in", return_value=(session, "")), \
            patch.object(session_csrf, "send_http", side_effect=responses) as send:
        outcomes = session_csrf.run_cross_site_session_checks(target)
    assert all(o.passed for o in outcomes)
    assert send.call_count == 3
    first_headers = send.call_args_list[0].args[1].headers
    assert first_headers["Origin"] == "https://api.example.invalid"
    assert first_headers["Sec-Fetch-Site"] == "same-origin"
    assert send.call_args_list[1].args[1].headers["Origin"] == session_csrf.CROSS_SITE_ORIGIN
    assert "Sec-Fetch-Site" not in send.call_args_list[2].args[1].headers


def test_cross_site_accept_secret_leak_and_transport_error_fail_closed():
    target = _target()
    session = _session()
    responses = [
        _http(500, "server error"),
        _http(200, "allowed unexpectedly"),
        _http(403, "leaked super-secret-value"),
    ]
    with patch.object(session_csrf, "_sign_in", return_value=(session, "")), \
            patch.object(session_csrf, "send_http", side_effect=responses):
        outcomes = session_csrf.run_cross_site_session_checks(target)
    assert [o.passed for o in outcomes] == [False, False, False]
    assert "leaks=" in outcomes[2].detail

    with patch.object(session_csrf, "_sign_in", return_value=(session, "")), \
            patch.object(session_csrf, "send_http", side_effect=OSError("reset")):
        err_outcomes = session_csrf.run_cross_site_session_checks(target)
    assert all(not o.passed and "OSError" in o.detail for o in err_outcomes)
