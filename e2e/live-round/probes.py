"""Reads that several live-round tests share: counts and features by protocol, and response shape checks."""
from __future__ import annotations

import re
from urllib.parse import quote

PROBLEM_TYPES = ("application/problem+json", "application/json", "application/xml", "text/xml")


def ogc_filter(text: str) -> str:
    return f"filter={quote(text)}&filter-lang=cql2-text"


def gsr_query(stack, layer, **params) -> dict:
    response = stack.get(layer.feature_server + "/query", params={"f": "json", **params})
    assert response.ok, response.text[:300]
    return response.json()


def gsr_count(stack, layer, where: str = "1=1") -> int:
    return gsr_query(stack, layer, where=where, returnCountOnly="true")["count"]


def ogc_features(stack, layer, query: str = "") -> dict:
    response = stack.get(f"{layer.ogc_items}?{query}")
    assert response.ok, response.text[:300]
    return response.json()


def odata_values(stack, layer, query: str) -> list[dict]:
    response = stack.get(f"{layer.odata_features}?{query}")
    assert response.ok, response.text[:300]
    return response.json()["value"]


def wfs_get(stack, layer, **params) -> str:
    query = {"service": "WFS", "version": "2.0.0", "request": "GetFeature", "typeNames": layer.wfs_type, **params}
    response = stack.get("/wfs", params=query)
    assert response.ok, response.text[:300]
    return response.text


def wfs_namespace(stack, layer) -> str:
    """The target namespace the stack publishes for a layer's WFS feature type."""
    text = wfs_get(stack, layer, request="DescribeFeatureType")
    return re.search(r'targetNamespace="([^"]+)"', text).group(1)


def wfs_hits(stack, layer, **params) -> int:
    text = wfs_get(stack, layer, resultType="hits", **params)
    return int(re.search(r'numberMatched="(\d+)"', text).group(1))


def counts_by_name(stack, layer, name: str) -> dict[str, int]:
    """How many features carry this name on each read surface."""
    where = f"name = '{name}'"
    return {
        "gsr": gsr_count(stack, layer, where),
        "ogc": len(ogc_features(stack, layer, ogc_filter(where))["features"]),
        "odata": len(odata_values(stack, layer, f"$filter=name eq '{name}'")),
        "wfs": wfs_get(stack, layer, count=1000).count(f">{name}<"),
    }


def has_document(response) -> bool:
    """A refusal carries a typed, non-empty body."""
    media = response.headers.get("Content-Type", "").split(";")[0].strip()
    return bool(response.content.strip()) and media in PROBLEM_TYPES


def gml_geometry_ids(document: str) -> tuple[int, list[str]]:
    geometries = re.findall(r"<gml:(?:Point|MultiPoint|LineString|MultiCurve|Polygon|MultiSurface)\b([^>]*)>", document)
    ids = [match.group(1) for attributes in geometries if (match := re.search(r'gml:id="([^"]+)"', attributes))]
    return len(geometries), ids
