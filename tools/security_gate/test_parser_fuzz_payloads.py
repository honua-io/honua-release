"""Direct deterministic tests for tools/security_gate/parser_fuzz_payloads.py."""

import io
import random
import time
from unittest.mock import patch
import zipfile

from security_gate import parser_fuzz_payloads as payloads
from security_gate.client import TargetConfig


def _target(admin_key: str = "") -> TargetConfig:
    return TargetConfig(
        base_url="https://api.example.invalid",
        sink_url="https://sink.example.invalid",
        layer_id="layer/with space",
        write_layer_id="write layer",
        service_name="svc name",
        admin_key=admin_key,
    )


def test_all_surface_builders_are_registered_and_deterministic():
    expected = {
        "cql2",
        "odata",
        "geoservices-where",
        "wkt-geojson",
        "xml-wfs-soap",
        "zip-import",
    }
    assert set(payloads.SURFACE_REQUEST_BUILDERS) == expected
    target = _target(admin_key="fixture-key")
    fixed_time = time.struct_time((2026, 1, 1, 0, 0, 0, 3, 1, 0))
    with patch.object(zipfile.time, "localtime", return_value=fixed_time):
        for surface, builder in payloads.SURFACE_REQUEST_BUILDERS.items():
            first = [builder(random.Random(101 + i), target, i) for i in range(4)]
            second = [builder(random.Random(101 + i), target, i) for i in range(4)]
            assert first == second, surface


def test_text_and_xml_builders_encode_target_and_alternate_modes():
    target = _target()
    cql2 = payloads.build_cql2_request(random.Random(1), target, 0)
    assert "/collections/layer%2Fwith%20space/items?filter-lang=cql2-text&filter=" in cql2.path
    odata = payloads.build_odata_request(random.Random(2), target, 0)
    assert "/odata/Layers(layer%2Fwith%20space)/Features?$filter=" in odata.path
    where = payloads.build_where_request(random.Random(3), target, 0)
    assert "/query?where=" in where.path and where.path.endswith("&f=json")

    wkt_get = payloads.build_wkt_geojson_request(random.Random(4), target, 0)
    wkt_post = payloads.build_wkt_geojson_request(random.Random(4), target, 1)
    assert wkt_get.method == "GET"
    assert wkt_post.method == "POST"
    assert wkt_post.headers["Content-Type"] == "application/geo+json"
    assert wkt_post.path == "/ogc/features/collections/write%20layer/items"

    xml_wfs = payloads.build_xml_request(random.Random(5), target, 0)
    xml_soap = payloads.build_xml_request(random.Random(5), target, 1)
    assert xml_wfs.method == "POST" and xml_wfs.path == "/wfs"
    assert xml_soap.method == "POST" and xml_soap.path == "/services" and xml_soap.headers["Content-Type"] == "text/xml"


def test_zip_builder_produces_all_four_adversarial_variants_and_optional_auth_header():
    no_key = payloads.build_zip_request(random.Random(0), _target(admin_key=""), 0)
    assert "X-API-Key" not in no_key.headers
    assert payloads.MULTIPART_BOUNDARY in no_key.headers["Content-Type"]

    with_key = payloads.build_zip_request(random.Random(1), _target(admin_key="k"), 1)
    assert with_key.headers["X-API-Key"] == "k"
    assert with_key.path == "/api/v1/admin/import/upload"
    assert b'name="TableName"\r\n\r\nfuzz_zip_1\r\n' in with_key.body

    traversal = payloads._make_adversarial_zip(random.Random(0), 0)
    with zipfile.ZipFile(io.BytesIO(traversal)) as zf:
        assert {"../../../etc/passwd", "layer.shp", "layer.dbf"} <= set(zf.namelist())

    bomb = payloads._make_adversarial_zip(random.Random(0), 1)
    with zipfile.ZipFile(io.BytesIO(bomb)) as zf:
        assert {"bomb.shp", "bomb.dbf"} <= set(zf.namelist())
        assert zf.getinfo("bomb.dbf").file_size == payloads.ZIP_BOMB_FILL_BYTES

    truncated = payloads._make_adversarial_zip(random.Random(0), 2)
    assert truncated.startswith(b"PK") and len(truncated) > 0

    corrupt = payloads._make_adversarial_zip(random.Random(0), 3)
    assert corrupt.startswith(b"PK\x03\x04")


def test_cql2_and_where_fuzz_tokens_avoid_input_guard_signatures():
    blocked = ("DROP TABLE", "UNION SELECT", "/*", "--", "\x00", "CASE WHEN")
    for token in (*payloads.CQL2_TOKENS, *payloads.WHERE_TOKENS):
        upper = token.upper()
        assert not any(sig in upper for sig in blocked), token
    assert "1=1" not in payloads.WHERE_TOKENS
