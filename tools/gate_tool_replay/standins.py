"""The stand-in servers of the unit tests, each opened as the install a scenario talks to."""
from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
import threading
from typing import Any

from cfn_drill_fakes import OPERATOR_KEY as DRILL_KEY, OPERATOR_SESSION, FakeAccount, Stack
from live_failure_suite.service_api import ServiceApi
from tools.live_failure_fake_service import OPERATOR_KEY, FakeService
from security_gate.client import TargetConfig, send_http
from security_gate.stand_in import FaultConfig, StandInServer
from tools.live_failure_fakes import ORIGIN, World

from .exchanges import Exchange, differences, unseen_states
from .refused_input import SERVICE, GateTarget
from .scenarios import DRILL, Install, recorded_run

# Dropping an imported table: the pinned image has no such route yet, so there is nothing to compare these answers with.
AHEAD_OF_THE_PINNED_SERVER = re.compile(r"DELETE /api/v1/admin/connections/[^/]+/tables/[^/]+/[^/]+")
OLD_KEY = ("old-key", "5d0f3c1e-8a7b-4c2d-9e6f-1a2b3c4d5e6f")


def live_suite_install() -> Install:
    world = World()
    return Install(ServiceApi(ORIGIN, OPERATOR_KEY, FakeService(world).send), world.time.clock())


def drill_install() -> Install:
    account = FakeAccount()
    stack = Stack("source", {}, [], 0.0, status="CREATE_COMPLETE")
    stack.data.keys[OLD_KEY[0]] = OLD_KEY[1]
    account.stacks[stack.name] = stack
    api = ServiceApi("https://source.example.invalid", DRILL_KEY, account.service.send)
    return Install(api, account.time.clock(), OPERATOR_SESSION, OLD_KEY)


@contextmanager
def security_gate_target() -> Iterator[GateTarget]:
    server = StandInServer(FaultConfig())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield GateTarget(TargetConfig(f"http://127.0.0.1:{server.server_address[1]}", sink_url="", admin_key="", service_name=SERVICE), send_http)
    finally:
        server.shutdown()
        server.server_close()


def run_on_standin(name: str) -> tuple[dict[str, Any], list[Exchange]]:
    install = drill_install() if name in DRILL else live_suite_install()
    reading, recorder = recorded_run(name, replace(install, gate_target=security_gate_target))
    return reading, recorder.exchanges


def standin_problems(name: str, real: list[Exchange]) -> list[str]:
    answered = [item for item in run_on_standin(name)[1] if not AHEAD_OF_THE_PINNED_SERVER.fullmatch(f"{item.method} {item.path}")]
    unseen = unseen_states(answered, real)
    return differences([item for item in answered if item.kind not in unseen], real)
