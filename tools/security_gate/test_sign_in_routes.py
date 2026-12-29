"""The checks of the routes that need an admin key, against a server that treats callers wrongly."""
from __future__ import annotations

from collections.abc import Iterator
import threading

import pytest

from security_gate.checks_boundary import run_auth_checks
from security_gate.client import TargetConfig
from security_gate.sign_in_routes import SIGN_IN_ROUTES
from security_gate.stand_in import ADMIN_TEST_KEY, FaultConfig, StandInServer

ANONYMOUS = {f"unauth-{name}" for name in SIGN_IN_ROUTES}
WITH_KEY = {f"control-{name}" for name in SIGN_IN_ROUTES}


@pytest.fixture
def stand_in() -> Iterator[tuple[TargetConfig, FaultConfig]]:
    faults = FaultConfig()
    server = StandInServer(faults)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield TargetConfig(f"http://127.0.0.1:{server.server_address[1]}", sink_url="", admin_key=ADMIN_TEST_KEY), faults
    finally:
        server.shutdown()
        server.server_close()


def failed(target: TargetConfig) -> set[str]:
    outcomes = {item.name: item.passed for item in run_auth_checks(target)}
    return {name for name in ANONYMOUS | WITH_KEY if not outcomes[name]}


def test_routes_that_ask_for_a_key_and_answer_with_one_pass(stand_in):
    target, _ = stand_in
    assert len(ANONYMOUS | WITH_KEY) == 4 and failed(target) == set()


@pytest.mark.parametrize(("reaction", "found"), [
    ("are missing", ANONYMOUS | WITH_KEY),
    ("fail", ANONYMOUS | WITH_KEY),
    ("answer everyone", ANONYMOUS),
    ("refuse for another reason", ANONYMOUS),
    ("refuse everyone", WITH_KEY),
])
def test_a_route_that_is_missing_or_treats_a_caller_wrongly_fails_the_gate(stand_in, reaction, found):
    target, faults = stand_in
    faults.sign_in_routes = reaction
    assert failed(target) == found
