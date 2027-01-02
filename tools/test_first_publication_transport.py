"""Registry transport retries when a connection drops or truncates."""
from __future__ import annotations

import http.client
import io
import urllib.error

import pytest

import first_publication_preflight as preflight

_CONNECTION_ERROR_FACTORIES = (
    lambda: http.client.RemoteDisconnected("closed"),
    lambda: http.client.IncompleteRead(b"{", 2),
    lambda: ConnectionResetError("reset"),
)


def _scripted_transport_errors(monkeypatch, phase: str, errors: list[Exception]):
    calls, sleeps = [], []

    class _Body(io.BytesIO):
        status = 200

        def geturl(self):
            return "https://registry.npmjs.org/x"

        def read(self, *args, **kwargs):
            if phase == "read" and errors:
                raise errors.pop(0)
            return super().read(*args, **kwargs)

    class _ErrorBody(urllib.error.HTTPError):
        def read(self, *args, **kwargs):
            if errors:
                raise errors.pop(0)
            return b""

    def urlopen(request, timeout):  # noqa: ARG001
        calls.append(request.full_url)
        if phase == "open" and errors:
            raise errors.pop(0)
        if phase == "http_error_read" and errors:
            raise _ErrorBody(request.full_url, 502, "Bad Gateway", {}, io.BytesIO())
        return _Body(b"{}")

    monkeypatch.setattr(preflight.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(preflight, "_sleep", sleeps.append)
    return calls, sleeps


@pytest.mark.parametrize("phase", ["open", "read", "http_error_read"])
@pytest.mark.parametrize("factory", _CONNECTION_ERROR_FACTORIES)
def test_transport_retries_dropped_or_truncated_connections_then_succeeds(monkeypatch, phase, factory):
    calls, sleeps = _scripted_transport_errors(monkeypatch, phase, [factory()])
    response = preflight.UrllibTransport().get("https://registry.npmjs.org/x")
    assert response.status == 200
    assert len(calls) == 2
    assert sleeps == [preflight.REQUEST_DELAYS[1]]


@pytest.mark.parametrize("phase", ["open", "read", "http_error_read"])
@pytest.mark.parametrize("factory", _CONNECTION_ERROR_FACTORIES)
def test_transport_raises_preflight_error_after_persistent_dropped_or_truncated_connections(monkeypatch, phase, factory):
    errors = [factory() for _ in preflight.REQUEST_DELAYS]
    calls, sleeps = _scripted_transport_errors(monkeypatch, phase, errors)
    with pytest.raises(preflight.PreflightError, match="registry probe failed"):
        preflight.UrllibTransport().get("https://registry.npmjs.org/x")
    assert len(calls) == len(preflight.REQUEST_DELAYS)
    assert sleeps == list(preflight.REQUEST_DELAYS[1:])
