"""Deterministic adversarial payload builders for bounded parser fuzzing."""

from __future__ import annotations

import io
import json
import random
from typing import Callable
from urllib.parse import quote
import zipfile

from .client import RequestSpec, TargetConfig, featureserver_layer_path
from .xml_routes import soap_request

MIN_NEST_DEPTH = 4
MAX_NEST_DEPTH = 48
MAX_TOKEN_REPEATS = 12
ZIP_BOMB_FILL_BYTES = 262144
ZIP_ENTRY_COUNT = 24
MULTIPART_BOUNDARY = "----HonuaFuzzBoundary7e3a9c"

CQL2_TOKENS = (
    "a=1", "AND", "OR", "NOT", "LIKE '%x%'", "IN (1,2,3)", "IS NULL",
    "BETWEEN 0 AND 9", "S_INTERSECTS(geom,POINT(0 0))", "name = 'alpha'",
    "''", "\"\"", "\\\\", "1/0", "999999999999999999999999999",
)
ODATA_TOKENS = (
    "a eq 1", "and", "or", "not", "contains(name,'x')", "startswith(name,'a')",
    "geo.intersects(geom,geography'SRID=4326;POINT(0 0)')", "id in (1,2,3)",
    "length(name) gt 0", "null", "''", "\u202e", "1 div 0",
)
WHERE_TOKENS = (
    "zone_code = 'A'", "AND", "OR", "NOT", "zone_code LIKE '%A%'", "OBJECTID IN (1,2)",
    "CAST(1 AS INT)", "''", "zone_code='a''b'", "0xdeadbeef", "a = 1", "b <> 2",
)
WKT_TEMPLATES = (
    "POINT({a} {b})",
    "LINESTRING({a} {b}, {c} {d})",
    "POLYGON(({a} {b}, {c} {b}, {c} {d}, {a} {b}))",
    "MULTIPOLYGON(((({a} {b}))))",
    "GEOMETRYCOLLECTION(POINT EMPTY, POLYGON((0 0, 1 1)))",
    "SRID=99999999;POINT({a} {b})",
    "POLYGON((NaN Inf, -Inf 0, 0 0))",
)
XML_FRAGMENTS = (
    "<fes:Filter xmlns:fes=\"http://www.opengis.net/fes/2.0\">",
    "<wfs:GetFeature service=\"WFS\" version=\"2.0.0\" xmlns:wfs=\"http://www.opengis.net/wfs/2.0\">",
    "<!DOCTYPE x [<!ENTITY a \"aaaaaaaaaa\"><!ENTITY b \"&a;&a;&a;&a;\">]>",
    "<StyledLayerDescriptor version=\"1.0.0\"><NamedLayer><Name>x</Name>",
    "<ogc:PropertyIsEqualTo><ogc:PropertyName>a</ogc:PropertyName><ogc:Literal>&lt;&gt;</ogc:Literal>",
    "<![CDATA[raw]]>",
)


def _nested_expr(rng: random.Random, tokens: tuple[str, ...]) -> str:
    depth = rng.randint(MIN_NEST_DEPTH, MAX_NEST_DEPTH)
    count = rng.randint(1, MAX_TOKEN_REPEATS)
    core = " ".join(rng.choice(tokens) for _ in range(count))
    close_depth = max(0, depth + rng.choice((-2, -1, 0, 1, 2)))
    return "(" * depth + core + ")" * close_depth


def _mutate_text(rng: random.Random, text: str) -> str:
    mode = rng.randrange(4)
    if mode == 0:
        return text + rng.choice(("\r\n", "'\"\\", ")))", "((("))
    if mode == 1:
        return text[: max(1, len(text) // 2)]
    if mode == 2:
        return text.replace(" ", rng.choice(("\t", "  ")))
    return text


def build_cql2_request(rng: random.Random, target: TargetConfig, _index: int) -> RequestSpec:
    lid = quote(str(target.layer_id), safe="")
    encoded = quote(_mutate_text(rng, _nested_expr(rng, CQL2_TOKENS)), safe="")
    return RequestSpec("GET", f"/ogc/features/collections/{lid}/items?filter-lang=cql2-text&filter={encoded}")


def build_odata_request(rng: random.Random, target: TargetConfig, _index: int) -> RequestSpec:
    lid = quote(str(target.layer_id), safe="")
    encoded = quote(_mutate_text(rng, _nested_expr(rng, ODATA_TOKENS)), safe="")
    return RequestSpec("GET", f"/odata/Layers({lid})/Features?$filter={encoded}")


def build_where_request(rng: random.Random, target: TargetConfig, _index: int) -> RequestSpec:
    encoded = quote(_mutate_text(rng, _nested_expr(rng, WHERE_TOKENS)), safe="")
    return RequestSpec("GET", f"{featureserver_layer_path(target)}/query?where={encoded}&f=json")


def _nested_geojson_bytes(rng: random.Random) -> bytes:
    depth = rng.randint(MIN_NEST_DEPTH, MAX_NEST_DEPTH)
    geom_type = rng.choice(("Point", "Polygon", "MultiPolygon", "GeometryCollection", "InvalidType"))
    if rng.randrange(2) == 0:
        coords = "[" * depth + "0,1" + "]" * max(0, depth + rng.choice((-1, 0, 1)))
        raw = f'{{"type":"Feature","geometry":{{"type":"{geom_type}","coordinates":{coords}}},"properties":{{}}}}'
        return raw.encode("utf-8")
    payload = {
        "type": "Feature",
        "geometry": {"type": geom_type, "coordinates": [rng.uniform(-1e9, 1e9), rng.uniform(-1e9, 1e9)]},
        "properties": {"fuzz": "x" * rng.randint(1, 256)},
    }
    return json.dumps(payload).encode("utf-8")


def build_wkt_geojson_request(rng: random.Random, target: TargetConfig, index: int) -> RequestSpec:
    if index % 2 == 0:
        lid = quote(str(target.layer_id), safe="")
        wkt = rng.choice(WKT_TEMPLATES).format(
            a=rng.choice(("0", "-9999", "1e308", "abc")),
            b=rng.choice(("0", "9999", "-1e308", "")),
            c=rng.choice(("1", "2", "NaN")),
            d=rng.choice(("1", "2", "Inf")),
        )
        expr = quote(_mutate_text(rng, f"S_INTERSECTS(geom,{wkt})"), safe="")
        return RequestSpec("GET", f"/ogc/features/collections/{lid}/items?filter-lang=cql2-text&filter={expr}")
    write_lid = quote(str(target.write_layer_id), safe="")
    return RequestSpec(
        "POST",
        f"/ogc/features/collections/{write_lid}/items",
        headers={"Content-Type": "application/geo+json"},
        body=_nested_geojson_bytes(rng),
    )


def build_xml_request(rng: random.Random, _target: TargetConfig, index: int) -> RequestSpec:
    depth = rng.randint(MIN_NEST_DEPTH, MAX_NEST_DEPTH)
    nested = "<n>" * depth + "v" + "</n>" * max(0, depth + rng.choice((-1, 0, 1)))
    doc = _mutate_text(rng, rng.choice(XML_FRAGMENTS) + nested)
    if index % 2 == 0:
        return RequestSpec("POST", "/wfs", headers={"Content-Type": "application/xml"}, body=doc.encode("utf-8"))
    return soap_request(doc)


def _write_entries(archive: zipfile.ZipFile, rng: random.Random) -> None:
    for entry_idx in range(ZIP_ENTRY_COUNT):
        archive.writestr(f"nested_{entry_idx}.shp", bytes(rng.getrandbits(8) for _ in range(32)))
        archive.writestr(f"nested_{entry_idx}.dbf", bytes(rng.getrandbits(8) for _ in range(32)))


def _make_adversarial_zip(rng: random.Random, variant: int) -> bytes:
    buf = io.BytesIO()
    if variant == 0:
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("../../../etc/passwd", b"traversal")
            archive.writestr("layer.shp", b"\x00" * 64)
            archive.writestr("layer.dbf", b"\x00" * 64)
        return buf.getvalue()
    if variant == 1:
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("bomb.shp", b"\x00" * 64)
            archive.writestr("bomb.dbf", b"A" * ZIP_BOMB_FILL_BYTES)
        return buf.getvalue()
    if variant == 2:
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            _write_entries(archive, rng)
        raw = buf.getvalue()
        return raw[: max(12, len(raw) // 2)]
    return b"PK\x03\x04" + bytes(rng.getrandbits(8) for _ in range(rng.randint(16, 128)))


def _multipart_zip_body(filename: str, payload: bytes, table_name: str) -> bytes:
    table_part = (
        f"--{MULTIPART_BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="TableName"\r\n\r\n'
        f"{table_name}\r\n"
    ).encode("utf-8")
    head = (
        f"--{MULTIPART_BOUNDARY}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/zip\r\n\r\n"
    ).encode("utf-8")
    return table_part + head + payload + f"\r\n--{MULTIPART_BOUNDARY}--\r\n".encode("utf-8")


def build_zip_request(rng: random.Random, target: TargetConfig, index: int) -> RequestSpec:
    body = _multipart_zip_body(f"fuzz-{index}.zip", _make_adversarial_zip(rng, index % 4), f"fuzz_zip_{index}")
    headers = {"Content-Type": f"multipart/form-data; boundary={MULTIPART_BOUNDARY}"}
    if target.admin_key:
        headers["X-API-Key"] = target.admin_key
    return RequestSpec("POST", "/api/v1/admin/import/upload", headers=headers, body=body)


SURFACE_REQUEST_BUILDERS: dict[str, Callable[[random.Random, TargetConfig, int], RequestSpec]] = {
    "cql2": build_cql2_request,
    "odata": build_odata_request,
    "geoservices-where": build_where_request,
    "wkt-geojson": build_wkt_geojson_request,
    "xml-wfs-soap": build_xml_request,
    "zip-import": build_zip_request,
}
