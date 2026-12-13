"""Reads of a projected 3D layer: every protocol returns the same point, the same counts and complete pages."""
from __future__ import annotations

import re

import pytest

from conftest import ANCHOR, ANCHOR_LONLAT, POINT_COUNT, PROJECTED_SRID
from live_stack import OGC_CRS
from probes import gml_geometry_ids, gsr_count, gsr_query, ogc_features, ogc_filter, odata_values, wfs_get, wfs_hits

ANCHOR_NAME = "pt000"
NATIVE_TOLERANCE = 0.01
LONLAT_TOLERANCE = 1e-3
PAGE = 7


def near(actual, expected, tolerance) -> bool:
    return len(actual) == len(expected) and all(abs(a - e) <= tolerance for a, e in zip(actual, expected))


@pytest.mark.found_live("honua-server#10172")
def test_import_keeps_the_source_crs_and_z(projected_import):
    assert projected_import["storedSrid"] == PROJECTED_SRID
    assert projected_import["reprojected"] is False


def test_gsr_returns_the_native_point_with_z(stack, source_layer):
    feature = gsr_query(stack, source_layer, where=f"name='{ANCHOR_NAME}'", returnZ="true")["features"][0]
    geometry = feature["geometry"]
    assert near((geometry["x"], geometry["y"], geometry["z"]), ANCHOR.values(), NATIVE_TOLERANCE)


def test_gsr_reprojects_to_wgs84(stack, source_layer):
    geometry = gsr_query(stack, source_layer, where=f"name='{ANCHOR_NAME}'", outSR=4326)["features"][0]["geometry"]
    assert near((geometry["x"], geometry["y"]), ANCHOR_LONLAT, LONLAT_TOLERANCE)


def test_ogc_returns_crs84_by_default_and_native_on_request(stack, source_layer):
    where = ogc_filter(f"name = '{ANCHOR_NAME}'")
    default = ogc_features(stack, source_layer, where)["features"][0]["geometry"]["coordinates"]
    assert near(default[:2], ANCHOR_LONLAT, LONLAT_TOLERANCE)
    response = stack.get(f"{source_layer.ogc_items}?{where}&crs={OGC_CRS.format(PROJECTED_SRID)}")
    assert str(PROJECTED_SRID) in response.headers.get("Content-Crs", "")
    assert near(response.json()["features"][0]["geometry"]["coordinates"][:2], (ANCHOR["x"], ANCHOR["y"]),
                NATIVE_TOLERANCE)


def test_wfs_gml_carries_the_native_position_in_three_dimensions(stack, source_layer):
    document = wfs_get(stack, source_layer, count=POINT_COUNT)
    assert 'srsDimension="3"' in document
    assert f"{ANCHOR['x']:.3f}" in document


def test_odata_and_stac_return_the_anchor_point(stack, source_layer):
    odata = odata_values(stack, source_layer, f"$filter=name eq '{ANCHOR_NAME}'")[0]["Geometry"]["coordinates"]
    assert near(odata[:2], (ANCHOR["x"], ANCHOR["y"]), NATIVE_TOLERANCE)
    stac = stack.get("/stac/search", params={"collections": source_layer.catalog_id, "limit": POINT_COUNT}).json()
    names = {feature["properties"].get("name"): feature["geometry"]["coordinates"] for feature in stac["features"]}
    assert near(names[ANCHOR_NAME][:2], ANCHOR_LONLAT, LONLAT_TOLERANCE)


def test_grpc_returns_the_native_point(grpc, source_layer):
    result = grpc.call("QueryFeatures", {"serviceId": source_layer.service, "layerId": source_layer.index,
                                         "where": f"name='{ANCHOR_NAME}'", "returnGeometry": True})
    assert result.ok, result
    assert f"{ANCHOR['x']:.3f}"[:9] in str(result.messages[0]["features"][0]["geometry"])


@pytest.mark.parametrize("bbox, crs", [
    ("-180,-90,180,90", None),
    ("-20037508,-20037508,20037508,20037508", 3857),
    (f"{ANCHOR['x'] - 1000},{ANCHOR['y'] - 1000},{ANCHOR['x'] + 1000},{ANCHOR['y'] + 1000}", PROJECTED_SRID),
])
def test_ogc_bbox_in_any_crs_matches_every_point(stack, source_layer, bbox, crs):
    query = f"bbox={bbox}&limit=1" + (f"&bbox-crs={OGC_CRS.format(crs)}" if crs else "")
    assert ogc_features(stack, source_layer, query)["numberMatched"] == POINT_COUNT


def test_gsr_wfs_and_stac_world_extents_match_every_point(stack, source_layer):
    envelope = {"geometry": "-20037508,-20037508,20037508,20037508", "inSR": 3857,
                "geometryType": "esriGeometryEnvelope"}
    assert gsr_query(stack, source_layer, returnCountOnly="true", **envelope)["count"] == POINT_COUNT
    assert wfs_hits(stack, source_layer, bbox="-90,-180,90,180,urn:ogc:def:crs:EPSG::4326") == POINT_COUNT
    stac = stack.get("/stac/search", params={"collections": source_layer.catalog_id, "bbox": "-180,-90,180,90",
                                             "limit": 1}).json()
    assert stac["numberMatched"] == POINT_COUNT


WEST_HALF = (ANCHOR["x"] - 10, ANCHOR["y"] - 10, ANCHOR["x"] + 112.5, ANCHOR["y"] + 1000)


def test_a_native_box_over_the_west_half_excludes_the_east_half(stack, source_layer):
    box = ",".join(str(value) for value in WEST_HALF)
    ogc = ogc_features(stack, source_layer, f"bbox={box}&limit=1&bbox-crs={OGC_CRS.format(PROJECTED_SRID)}")
    gsr = gsr_query(stack, source_layer, returnCountOnly="true", geometry=box, inSR=PROJECTED_SRID,
                    geometryType="esriGeometryEnvelope")
    assert (ogc["numberMatched"], gsr["count"]) == (POINT_COUNT // 2, POINT_COUNT // 2)


MAX_PAGES = POINT_COUNT // PAGE + 2


def walk_ogc(stack, layer) -> list:
    names, url = [], f"{layer.ogc_items}?limit={PAGE}&sortby=cat"
    for _ in range(MAX_PAGES):
        if not url:
            return names
        page = stack.get(url.replace(stack.base_url, "")).json()
        names += [feature["properties"]["name"] for feature in page["features"]]
        url = next((link["href"] for link in page.get("links", []) if link.get("rel") == "next"), None)
    pytest.fail(f"OGC paging still had a next link after {MAX_PAGES} pages")


def walk_gsr(stack, layer) -> list:
    names, offset = [], 0
    for _ in range(MAX_PAGES):
        page = gsr_query(stack, layer, where="1=1", outFields="name", orderByFields="cat",
                         resultOffset=offset, resultRecordCount=PAGE)
        names += [feature["attributes"]["name"] for feature in page["features"]]
        offset += PAGE
        if not page.get("exceededTransferLimit"):
            return names
    pytest.fail(f"GeoServices paging still exceeded the transfer limit after {MAX_PAGES} pages")


def walk_odata(stack, layer) -> list:
    names = []
    for skip in range(0, POINT_COUNT + PAGE, PAGE):
        names += [row["name"] for row in odata_values(stack, layer, f"$top={PAGE}&$skip={skip}&$orderby=cat")]
    return names


def walk_wfs(stack, layer) -> list:
    names = []
    for start in range(0, POINT_COUNT + PAGE, PAGE):
        page = wfs_get(stack, layer, count=PAGE, startIndex=start, sortBy="cat")
        names += re.findall(r"<[\w]+:name>(pt\d+)</", page)
    return names


@pytest.mark.parametrize("walk", [walk_ogc, walk_gsr, walk_odata, walk_wfs], ids=["ogc", "gsr", "odata", "wfs"])
def test_paging_on_a_non_unique_sort_returns_every_feature_once(stack, source_layer, walk):
    names = walk(stack, source_layer)
    assert len(names) == POINT_COUNT and len(set(names)) == POINT_COUNT


@pytest.mark.found_live("honua-server#11045")
@pytest.mark.parametrize("layer_fixture", ["source_layer", "projected_layer"])
def test_every_wfs_geometry_has_a_unique_gml_id(stack, request, layer_fixture):
    geometries, ids = gml_geometry_ids(wfs_get(stack, request.getfixturevalue(layer_fixture), count=20))
    assert geometries and len(ids) == geometries and len(set(ids)) == len(ids)


def test_layer_index_and_catalog_id_name_the_same_layer(stack, projected_layer):
    described = stack.get(projected_layer.feature_server, params={"f": "json"}).json()
    collection = stack.get(f"/ogc/features/collections/{projected_layer.catalog_id}").json()
    assert described["name"] == projected_layer.table
    assert gsr_count(stack, projected_layer) == ogc_features(stack, projected_layer, "limit=1")["numberMatched"]
    assert collection["id"] == str(projected_layer.catalog_id)


@pytest.mark.found_live("honua-server#10955")
def test_temporal_column_filters_on_gsr_ogc_and_stac(stack, projected_layer):
    first_ten_days = ("2026-01-01T00:00:00Z", "2026-01-10T23:59:59Z")
    millis = "1767225600000,1768089599000"
    assert gsr_query(stack, projected_layer, where="1=1", time=millis, returnCountOnly="true")["count"] == 10
    interval = "/".join(first_ten_days)
    assert ogc_features(stack, projected_layer, f"datetime={interval}&limit=1")["numberMatched"] == 10
    stac = stack.get("/stac/search", params={"collections": projected_layer.catalog_id, "datetime": interval,
                                             "limit": 1}).json()
    assert stac["numberMatched"] == 10
