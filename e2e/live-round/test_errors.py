"""Refusals: each names what was wrong, carries a typed body and, for a wrong method, an Allow header."""
from __future__ import annotations

import pytest

from agent_key import mcp_path
from probes import gsr_query, has_document

@pytest.mark.parametrize("params, named", [
    ({"orderByFields": "nope DESC"}, "orderByFields"),
    ({"geometry": "0,0,1,1", "spatialRel": "notARelation"}, "spatialRel"),
])
def test_gsr_names_the_bad_parameter(stack, source_layer, params, named):
    error = gsr_query(stack, source_layer, where="1=1", **params)["error"]
    assert named in " ".join([error.get("message", "")] + error.get("details", []))


def test_stac_refuses_an_unknown_format_by_name(stack, source_layer):
    for path in ("/stac/search", f"/stac/collections/{source_layer.catalog_id}/items"):
        response = stack.get(path, params={"f": "bogus"})
        assert response.status_code == 400 and has_document(response) and "bogus" in response.text


@pytest.mark.parametrize("path", [
    "/ogc/features/collections/{id}/nope",
    "/ogc/tiles/collections/{id}/nope",
    "/stac/collections/{id}/nope",
])
def test_unmatched_ogc_and_stac_paths_return_a_problem(stack, source_layer, path):
    response = stack.get(path.format(id=source_layer.catalog_id))
    assert response.status_code == 404 and has_document(response)


@pytest.mark.parametrize("method, path", [
    ("PUT", "/wfs"),
    ("DELETE", "/api/v1/admin/services/{service}/layers/{index}/export?format=csv"),
])
def test_a_wrong_method_is_refused_with_a_body_and_allow(stack, projected_layer, method, path):
    assert_wrong_method(stack.request(method, path.format(service=projected_layer.service, index=projected_layer.index)))


def test_a_wrong_method_on_mcp_is_refused_with_a_body_and_allow(stack, agent_key):
    assert_wrong_method(stack.request("PUT", mcp_path(agent_key), key=agent_key))


def assert_wrong_method(response):
    assert response.status_code == 405 and has_document(response) and response.headers.get("Allow")


@pytest.mark.parametrize("method, path", [
    ("PUT", "/ogc/services/{service}/wms?service=WMS&request=GetCapabilities"),
    ("DELETE", "/ogc/services/{service}/wmts?service=WMTS&request=GetCapabilities"),
    ("GET", "{temporal}/as-of?generation=-5"),
    ("GET", "{temporal}/as-of?generation=abc"),
    ("PUT", "{temporal}/capabilities"),
    ("GET", "/api/nope"),
    ("GET", "/ogc/nope"),
    ("GET", "/rest/nope"),
])
def test_every_refusal_carries_a_body(stack, projected_layer, method, path):
    response = stack.request(method, path.format(temporal=projected_layer.temporal, service=projected_layer.service))
    assert 400 <= response.status_code < 500 and has_document(response)


def test_open_start_datetime_intervals_pass_the_waf(stack, projected_layer):
    for path in (projected_layer.ogc_items, "/stac/search"):
        response = stack.get(path, params={"datetime": "../2026-01-10T00:00:00Z", "limit": 1,
                                           **({"collections": projected_layer.catalog_id} if "stac" in path else {})})
        assert response.status_code == 200, response.status_code
