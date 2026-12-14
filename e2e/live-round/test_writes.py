"""Writes through every editing protocol: read back everywhere, keep Z, stay idempotent and refuse cleanly."""
from __future__ import annotations

import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import pytest

from conftest import ANCHOR, PROJECTED_SRID
from live_stack import OGC_CRS
from probes import counts_by_name, gsr_count, gsr_query, odata_values, wfs_namespace

VERTEX_LIMIT = 50_000
PARALLEL_WRITERS = 8
Z_LINE = [[-157.5, 21.5, 11.5], [-157.49, 21.51, 12.5]]


def unique(label: str) -> str:
    return f"{label}_{secrets.token_hex(3)}"


def gsr_apply_edits(stack, layer, adds: list, headers: dict | None = None):
    return stack.post(layer.feature_server + "/applyEdits", headers=headers,
                      data={"f": "json", "adds": json.dumps(adds)})


def gsr_point(name: str, z: float = 1.0) -> dict:
    return {"attributes": {"name": name}, "geometry": {"x": ANCHOR["x"] + 500, "y": ANCHOR["y"] + 500, "z": z,
                                                     "spatialReference": {"wkid": PROJECTED_SRID}}}


def grpc_add(layer, name: str, key: str = "") -> dict:
    request = {"serviceId": layer.service, "layerId": layer.index, "adds": [{
        "attributes": {"name": {"stringValue": name}},
        "geometry": {"point": {"x": ANCHOR["x"] + 600, "y": ANCHOR["y"] + 600, "z": 3.0}}}]}
    return {**request, "idempotencyKey": key} if key else request


def test_a_gsr_add_reads_back_on_every_protocol(stack, projected_layer):
    name = unique("xw_gsr")
    assert gsr_apply_edits(stack, projected_layer, [gsr_point(name)]).json()["addResults"][0]["success"]
    assert counts_by_name(stack, projected_layer, name) == {"gsr": 1, "ogc": 1, "odata": 1, "wfs": 1}


def test_a_grpc_add_reads_back_on_every_protocol(stack, grpc, projected_layer):
    name = unique("xw_grpc")
    result = grpc.call("ApplyEdits", grpc_add(projected_layer, name))
    assert result.ok and result.messages[0]["addResults"][0]["success"], result
    assert counts_by_name(stack, projected_layer, name) == {"gsr": 1, "ogc": 1, "odata": 1, "wfs": 1}


def test_gsr_and_grpc_writes_keep_z(stack, grpc, projected_layer):
    gsr_name, grpc_name = unique("z_gsr"), unique("z_grpc")
    gsr_apply_edits(stack, projected_layer, [gsr_point(gsr_name, z=42.5)])
    grpc.call("ApplyEdits", grpc_add(projected_layer, grpc_name))
    for name, z in ((gsr_name, 42.5), (grpc_name, 3.0)):
        feature = gsr_query(stack, projected_layer, where=f"name='{name}'", returnZ="true")["features"][0]
        assert feature["geometry"]["z"] == pytest.approx(z)


def test_an_odata_attribute_patch_reads_back_on_gsr(stack, projected_layer):
    name = unique("patch")
    object_id = gsr_apply_edits(stack, projected_layer, [gsr_point(name)]).json()["addResults"][0]["objectId"]
    response = stack.request("PATCH", f"{projected_layer.odata_features}({object_id})", json={"score": 99})
    assert response.ok, response.text[:300]
    assert gsr_count(stack, projected_layer, f"name='{name}' AND score=99") == 1


def test_gsr_idempotency_key_replays_and_refuses_a_different_payload(stack, projected_layer):
    key, name = unique("gsr-key"), unique("idem_gsr")
    first = gsr_apply_edits(stack, projected_layer, [gsr_point(name)], {"Idempotency-Key": key})
    replay = gsr_apply_edits(stack, projected_layer, [gsr_point(name)], {"Idempotency-Key": key})
    other = unique("other")
    different = gsr_apply_edits(stack, projected_layer, [gsr_point(other)], {"Idempotency-Key": key})
    assert first.json()["addResults"] == replay.json()["addResults"]
    assert different.json()["error"]["code"] == 409
    assert gsr_count(stack, projected_layer, f"name='{name}'") == 1
    assert gsr_count(stack, projected_layer, f"name='{other}'") == 0


def test_grpc_idempotency_key_replays_and_refuses_a_different_payload(stack, grpc, projected_layer):
    key, name = unique("grpc-key"), unique("idem_grpc")
    first = grpc.call("ApplyEdits", grpc_add(projected_layer, name, key))
    replay = grpc.call("ApplyEdits", grpc_add(projected_layer, name, key))
    other = unique("other")
    different = grpc.call("ApplyEdits", grpc_add(projected_layer, other, key))
    assert first.messages[0]["addResults"] == replay.messages[0]["addResults"]
    assert different.grpc_status == "3" and "different" in (different.grpc_message or "")
    assert gsr_count(stack, projected_layer, f"name='{name}'") == 1
    assert gsr_count(stack, projected_layer, f"name='{other}'") == 0


def test_parallel_unconditional_grpc_updates_all_apply(stack, grpc, projected_layer):
    name = unique("conc")
    object_id = gsr_apply_edits(stack, projected_layer, [gsr_point(name)]).json()["addResults"][0]["objectId"]

    def update(score: int):
        return grpc.call("ApplyEdits", {"serviceId": projected_layer.service, "layerId": projected_layer.index,
                                        "updates": [{"id": object_id, "attributes": {"score": {"int64Value": score}}}]})
    with ThreadPoolExecutor(PARALLEL_WRITERS) as pool:
        results = list(pool.map(update, range(1000, 1000 + PARALLEL_WRITERS)))
    assert all(result.ok and result.messages[0]["updateResults"][0]["success"] for result in results), results


def test_odata_if_match_lets_exactly_one_racing_writer_win(stack, projected_layer):
    name = unique("etag")
    object_id = gsr_apply_edits(stack, projected_layer, [gsr_point(name)]).json()["addResults"][0]["objectId"]
    etag = stack.get(f"{projected_layer.odata_features}({object_id})").headers["ETag"]

    def patch(score: int):
        return stack.request("PATCH", f"{projected_layer.odata_features}({object_id})", json={"score": score},
                             headers={"If-Match": etag}).status_code
    with ThreadPoolExecutor(PARALLEL_WRITERS) as pool:
        statuses = sorted(pool.map(patch, range(PARALLEL_WRITERS)))
    assert statuses.count(412) == PARALLEL_WRITERS - 1 and statuses[0] < 300, statuses


def test_ogc_and_odata_name_the_vertex_limit(stack, projected_layer):
    points = [[ANCHOR["x"] + index * 0.01, ANCHOR["y"], 1.0] for index in range(VERTEX_LIMIT + 1)]
    geometry = {"type": "MultiPoint", "coordinates": points}
    ogc = stack.post(f"{projected_layer.ogc_items}?crs={OGC_CRS.format(PROJECTED_SRID)}",
                     data=json.dumps({"type": "Feature", "properties": {"name": "big"}, "geometry": geometry}),
                     headers={"Content-Type": "application/geo+json"})
    odata = stack.post(projected_layer.odata_features, json={"name": "big", "Geometry": geometry})
    for response in (ogc, odata):
        assert 400 <= response.status_code < 500 and "50,000" in response.text, response.text[:300]


@pytest.mark.parametrize("geometry", [
    {"x": 5, "z": 1},
    {"x": None, "y": None, "z": None},
    {"paths": [[[0, 0, 0], [1, 1, 1]]]},
    {"x": 1e308, "y": 1e308},
], ids=["missing-y", "nulls", "wrong-family", "no-z-on-a-z-layer"])
def test_gsr_refuses_a_malformed_geometry_per_feature(stack, projected_layer, geometry):
    response = gsr_apply_edits(stack, projected_layer, [{"attributes": {"name": "bad"}, "geometry": geometry}])
    assert response.ok
    result = response.json()["addResults"][0]
    assert result["success"] is False and result.get("error")


@dataclass(frozen=True)
class WfsFeature:
    """One feature for a WFS-T Insert: its name attribute and its GML geometry."""
    name: str
    geometry_gml: str


def wfs_insert(stack, layer, feature: WfsFeature) -> str:
    namespace = layer.wfs_type.split(":")[0]
    return (f'<wfs:Transaction service="WFS" version="2.0.0" xmlns:wfs="http://www.opengis.net/wfs/2.0" '
            f'xmlns:gml="http://www.opengis.net/gml/3.2" xmlns:{namespace}="{wfs_namespace(stack, layer)}"><wfs:Insert>'
            f'<{layer.wfs_type}><{namespace}:name>{feature.name}</{namespace}:name><{namespace}:geometry>{feature.geometry_gml}'
            f'</{namespace}:geometry></{layer.wfs_type}></wfs:Insert></wfs:Transaction>')


def z_line_gml() -> str:
    positions = " ".join(str(value) for point in Z_LINE for value in (point[1], point[0], point[2]))
    return (f'<gml:LineString srsName="urn:ogc:def:crs:EPSG::4326" srsDimension="3">'
            f'<gml:posList>{positions}</gml:posList></gml:LineString>')


def positions(coordinates) -> list[list[float]]:
    """Every position of a GeoJSON coordinate array, at any nesting depth."""
    if coordinates and isinstance(coordinates[0], (int, float)):
        return [coordinates]
    return [position for part in coordinates for position in positions(part)]


@pytest.mark.parametrize("protocol", ["ogc", "odata", "wfs"])
def test_z_geometry_writes_succeed_on_a_z_layer(stack, z_line_layer, protocol):
    geometry = {"type": "LineString", "coordinates": Z_LINE}
    if protocol == "ogc":
        response = stack.post(z_line_layer.ogc_items, data=json.dumps(
            {"type": "Feature", "properties": {"name": "z_ogc"}, "geometry": geometry}),
            headers={"Content-Type": "application/geo+json"})
    elif protocol == "odata":
        response = stack.post(z_line_layer.odata_features, json={"name": "z_odata", "Geometry": geometry})
    else:
        response = stack.post("/wfs", data=wfs_insert(stack, z_line_layer, WfsFeature("z_wfs", z_line_gml())), headers={"Content-Type": "text/xml"})
    assert response.status_code < 300 and "Exception" not in response.text, response.text[:400]
    rows = odata_values(stack, z_line_layer, f"$filter=name eq 'z_{protocol}'")
    assert rows, f"z_{protocol} was not stored"
    stored = positions(rows[-1]["Geometry"]["coordinates"])
    assert [position[2] for position in stored] == pytest.approx([point[2] for point in Z_LINE]), stored
