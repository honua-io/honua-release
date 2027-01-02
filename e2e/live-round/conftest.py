"""Live round against one installed stack: the stack URL and an admin key come from options or environment.

Every layer, service, table and key the round needs is created here under a per-run prefix and removed
when the session ends. Tests that send refused credentials run last and share one budget, so a round
never reaches the server's failed-login lockout (10 refusals per 15 minutes per client).
"""
from __future__ import annotations

import datetime as dt
import os
import secrets
from pathlib import Path

import pytest

from grpc_web import FeatureServiceClient, compile_feature_service
from live_stack import EDITING, PublishRequest, RoundResources, StackClient
from agent_key import READING_AGENT_GRANTS

FAILED_LOGIN_BUDGET = 9
ANCHOR = {"x": 547832.577, "y": 4173444.324, "z": 99.01}
ANCHOR_LONLAT = (-122.4573, 37.7070)
PROJECTED_SRID = 26910
POINT_COUNT = 60


def pytest_addoption(parser):
    group = parser.getgroup("live-round")
    group.addoption("--stack-url", default=os.environ.get("HONUA_LIVE_URL"), help="Stack base URL")
    group.addoption("--api-key", default=os.environ.get("HONUA_LIVE_API_KEY"), help="Admin API key")
    group.addoption("--proto-root", default=os.environ.get("HONUA_LIVE_PROTO_ROOT"),
                    help="Directory holding geospatial/v1/*.proto")
    group.addoption("--user-agent", default=os.environ.get("HONUA_LIVE_USER_AGENT", "honua-live-round/1"))


def pytest_collection_modifyitems(config, items):
    items.sort(key=lambda item: item.get_closest_marker("failed_login") is not None)


class FailedLoginBudget:
    def __init__(self, limit: int):
        self.remaining = limit

    def spend(self) -> None:
        assert self.remaining > 0, "the round would exceed its failed-login budget"
        self.remaining -= 1


@pytest.fixture(scope="session")
def failed_logins() -> FailedLoginBudget:
    return FailedLoginBudget(FAILED_LOGIN_BUDGET)


@pytest.fixture(scope="session")
def stack(pytestconfig) -> StackClient:
    url, key = pytestconfig.getoption("stack_url"), pytestconfig.getoption("api_key")
    if not url or not key:
        pytest.fail("set --stack-url and --api-key (or HONUA_LIVE_URL and HONUA_LIVE_API_KEY)")
    return StackClient(url, key, pytestconfig.getoption("user_agent"))


@pytest.fixture(scope="session")
def resources(stack):
    prefix = "lr" + dt.datetime.now(dt.timezone.utc).strftime("%m%d%H%M") + secrets.token_hex(2)
    made = RoundResources(stack, prefix)
    yield made
    leftovers = made.remove_all()
    assert not leftovers, f"cleanup left resources behind: {leftovers}"


@pytest.fixture(scope="session")
def grpc(pytestconfig, stack) -> FeatureServiceClient:
    root = pytestconfig.getoption("proto_root")
    if not root or not (Path(root) / "geospatial/v1/feature_service.proto").is_file():
        pytest.fail("set --proto-root (or HONUA_LIVE_PROTO_ROOT) to a geospatial-grpc checkout")
    return FeatureServiceClient(stack, compile_feature_service(Path(root)))


def projected_points() -> dict:
    start = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    features = []
    for index in range(POINT_COUNT):
        x = ANCHOR["x"] + 25.0 * (index % 10)
        y = ANCHOR["y"] + 25.0 * (index // 10)
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [x, y, ANCHOR["z"] + index]},
                         "properties": {"name": f"pt{index:03d}", "cat": "even" if index % 2 == 0 else "odd",
                                        "score": index % 7, "obs_date": (start + dt.timedelta(days=index)).isoformat()}})
    return {"type": "FeatureCollection", "features": features,
            "crs": {"type": "name", "properties": {"name": f"urn:ogc:def:crs:EPSG::{PROJECTED_SRID}"}}}


def z_lines() -> dict:
    features = [{"type": "Feature", "properties": {"name": f"line{index:02d}"}, "geometry": {
        "type": "LineString", "coordinates": [[-157.9 + 0.01 * index, 21.3, 5.0], [-157.89 + 0.01 * index, 21.31, 6.5]]}}
        for index in range(12)]
    return {"type": "FeatureCollection", "features": features}


@pytest.fixture(scope="session")
def projected_import(resources):
    return resources.import_geojson("utmpts", projected_points())


@pytest.fixture(scope="session")
def projected_layer(resources, projected_import):
    options = {"hasZ": True, "capabilities": EDITING, "supportsAttachments": True, "temporalColumn": "obs_date"}
    request = PublishRequest(resources.name("svc"), "utmpts", "Point", options=options)
    return resources.publish(projected_import, request)


@pytest.fixture(scope="session")
def source_layer(resources, projected_import):
    request = PublishRequest(resources.name("src"), "utmsrc", "Point", "source", {"hasZ": True})
    return resources.publish(projected_import, request)


@pytest.fixture(scope="session")
def z_line_layer(resources):
    imported = resources.import_geojson("zlines", z_lines())
    request = PublishRequest(resources.name("z"), "zlines", "LineString", options={
        "hasZ": True, "capabilities": EDITING})
    return resources.publish(imported, request)


@pytest.fixture(scope="session")
def reader_key(resources, projected_layer) -> str:
    return resources.create_key("reader", [f"read:{projected_layer.service}/*"])[1]


@pytest.fixture(scope="session")
def agent_key(resources) -> str:
    return resources.create_key("agent", READING_AGENT_GRANTS)[1]


@pytest.fixture(scope="session")
def revoked_key(resources, projected_layer) -> str:
    key_id, key = resources.create_key("revoked", [f"read:{projected_layer.service}/*"])
    assert resources.revoke_key(key_id) == 200
    return key
