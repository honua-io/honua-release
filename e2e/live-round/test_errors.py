"""Refusals: each names what was wrong, carries a typed body and, for a wrong method, an Allow header."""
from __future__ import annotations

import pytest

from probes import gsr_query, has_document

OPEN_EMPTY_BODIES = pytest.mark.xfail(reason="honua-server#11093: empty refusal bodies remain on these routes",
                                      strict=False)


@pytest.mark.found_live("honua-server#11000")
@pytest.mark.parametrize("params, named", [
    ({"orderByFields": "nope DESC"}, "orderByFields"),
    ({"geometry": "0,0,1,1", "spatialRel": "esriSpatialRelBogus"}, "spatialRel"),
])
def test_gsr_names_the_bad_parameter(stack, source_layer, params, named):
    error = gsr_query(stack, source_layer, where="1=1", **params)["error"]
    assert named in " ".join([error.get("message", "")] + error.get("details", []))


@pytest.mark.found_live("honua-server#11001")
def test_stac_refuses_an_unknown_format_by_name(stack, source_layer):
    for path in ("/stac/search", f"/stac/collections/{source_layer.catalog_id}/items"):
        response = stack.get(path, params={"f": "bogus"})
        assert response.status_code == 400 and has_document(response) and "bogus" in response.text


@pytest.mark.found_live("honua-server#11044")
@pytest.mark.parametrize("path", [
    "/ogc/features/collections/{id}/nope",
    "/ogc/tiles/collections/{id}/nope",
    "/stac/collections/{id}/nope",
])
def test_unmatched_ogc_and_stac_paths_return_a_problem(stack, source_layer, path):
    response = stack.get(path.format(id=source_layer.catalog_id))
    assert response.status_code == 404 and has_document(response)


@pytest.mark.found_live("honua-server#11079")
@pytest.mark.parametrize("method, path", [
    ("PUT", "/wfs"),
    ("PUT", "/mcp"),
    ("DELETE", "/api/v1/admin/services/{service}/layers/{index}/export?format=csv"),
])
def test_a_wrong_method_is_refused_with_a_body_and_allow(stack, projected_layer, method, path):
    response = stack.request(method, path.format(service=projected_layer.service, index=projected_layer.index))
    assert response.status_code == 405 and has_document(response) and response.headers.get("Allow")


@pytest.mark.found_live("honua-server#11093")
@pytest.mark.parametrize("method, path", [
    pytest.param("PUT", "/wms", marks=OPEN_EMPTY_BODIES),
    pytest.param("DELETE", "/wmts", marks=OPEN_EMPTY_BODIES),
    ("GET", "{temporal}/as-of?generation=-5"),
    pytest.param("PUT", "{temporal}/capabilities", marks=OPEN_EMPTY_BODIES),
    pytest.param("GET", "/api/nope", marks=OPEN_EMPTY_BODIES),
    pytest.param("GET", "/ogc/nope", marks=OPEN_EMPTY_BODIES),
    pytest.param("GET", "/rest/nope", marks=OPEN_EMPTY_BODIES),
])
def test_every_refusal_carries_a_body(stack, projected_layer, method, path):
    response = stack.request(method, path.format(temporal=projected_layer.temporal))
    assert 400 <= response.status_code < 500 and has_document(response)


@pytest.mark.xfail(reason="the Launch Stack WAF refuses '../' in query arguments", strict=False)
def test_open_start_datetime_intervals_pass_the_waf(stack, projected_layer):
    for path in (projected_layer.ogc_items, "/stac/search"):
        response = stack.get(path, params={"datetime": "../2026-01-10T00:00:00Z", "limit": 1,
                                           **({"collections": projected_layer.catalog_id} if "stac" in path else {})})
        assert response.status_code == 200, response.status_code
