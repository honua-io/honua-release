"""Unit coverage for generated format fixtures; no Docker daemon or server is required."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock

import pytest


MODULE_PATH = Path(__file__).parent / "drivers" / "formats" / "formats.py"


def _load_formats_module():
    spec = importlib.util.spec_from_file_location("format_driver_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_docker_user_args_are_portable(monkeypatch):
    formats = _load_formats_module()
    monkeypatch.delattr(os, "getuid", raising=False)
    monkeypatch.delattr(os, "getgid", raising=False)
    assert formats.docker_user_args() == []


def _configure_formats(monkeypatch, tmp_path):
    formats = _load_formats_module()
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "source.geojson").write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    monkeypatch.setattr(formats, "FIX", fixtures)
    monkeypatch.setattr(formats, "WORK", tmp_path / "samples")
    formats.WORK.mkdir()
    return formats


class _OkResult:
    returncode = 0
    stderr = b""


def test_filegdb_fixture_is_a_gdb_zip(monkeypatch, tmp_path):
    formats = _configure_formats(monkeypatch, tmp_path)

    def fake_run(command, **_kwargs):
        assert "OpenFileGDB" in command
        gdb = formats.WORK / "sample.gdb"
        gdb.mkdir()
        (gdb / "a00000001.gdbtable").write_bytes(b"fixture")
        return _OkResult()

    monkeypatch.setattr(formats.subprocess, "run", fake_run)
    archive = formats.gdal_filegdb_zip()
    assert archive is not None

    import zipfile
    with zipfile.ZipFile(archive) as zf:
        assert zf.namelist() == ["sample.gdb/a00000001.gdbtable"]


def test_binary_output_requires_expected_content_type(monkeypatch):
    formats = _load_formats_module()
    monkeypatch.setattr(formats, "EXPORT_LAYER", 9)
    monkeypatch.setattr(formats, "service_layer_index", lambda: 0)

    class Response:
        headers = Message()
        headers["Content-Type"] = "application/vnd.apache.arrow.stream"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b"arrow-payload"

    monkeypatch.setattr(formats.urllib.request, "urlopen", lambda *_args, **_kwargs: Response())
    status, note = formats.query_binary_output("arrow", "application/vnd.apache.arrow.stream")
    assert status == "pass"
    assert "arrow" in note

    status, note = formats.query_binary_output("arrow", "application/geobuf")
    assert status == "fail"
    assert "content type" in note


def test_csv_read_declares_the_source_crs_its_wkt_column_cannot_carry(monkeypatch):
    # honua-server cac74b17 (direct import CRS contract): a CSV whose WKT geometry column has no
    # CRS is refused with import.source_srid_required unless SourceSrid names it. TargetSrid alone
    # does not count. The committed fixture is WGS 84.
    formats = _load_formats_module()
    seen = []

    def fake_import(path, table, extra=None, ctype="application/octet-stream"):
        seen.append((path.name, dict(extra or {}), ctype))
        if (extra or {}).get("SourceSrid") != "4326":
            return False, 0, "Csv", "import.source_srid_required"
        return True, 2, "Csv", ""

    monkeypatch.setattr(formats, "import_file", fake_import)
    status, count, note = formats.read_csv()
    assert (status, count) == ("pass", 2), note
    assert seen == [("sample.csv", {"SourceSrid": "4326"}, "text/csv")]


def test_gdal_image_is_digest_pinned_off_alpine_small():
    formats = _load_formats_module()
    assert "@sha256:" in formats.GDAL_IMAGE
    assert "alpine-small" not in formats.GDAL_IMAGE
    assert not formats.GDAL_IMAGE.endswith(":latest")


def test_gdal_convert_passes_driver_and_extra_args(monkeypatch, tmp_path):
    formats = _configure_formats(monkeypatch, tmp_path)
    seen = []

    def fake_run(command, **_kwargs):
        seen.append(command)
        (formats.WORK / "sample.geoparquet").write_bytes(b"PAR1")
        return _OkResult()

    monkeypatch.setattr(formats.subprocess, "run", fake_run)
    out = formats.gdal_convert("Parquet", "sample.geoparquet", ["-lco", "GEOMETRY_ENCODING=WKB"])
    assert out == formats.WORK / "sample.geoparquet"
    assert len(seen) == 1
    assert seen[0][-6:] == ["-f", "Parquet", "/d/sample.geoparquet", "/d/source.geojson", "-lco", "GEOMETRY_ENCODING=WKB"]


def test_gdal_shapefile_zip_falls_back_to_host_zip(monkeypatch, tmp_path):
    formats = _configure_formats(monkeypatch, tmp_path)

    def fake_run(_command, **_kwargs):
        shpdir = formats.WORK / "shp"
        shpdir.mkdir()
        (shpdir / "layer.shp").write_bytes(b"shp")
        return _OkResult()

    monkeypatch.setattr(formats.subprocess, "run", fake_run)
    archive = formats.gdal_shapefile_zip()
    assert archive is not None

    import zipfile
    with zipfile.ZipFile(archive) as zf:
        assert zf.namelist() == ["layer.shp"]


def _run_format_driver(monkeypatch, tmp_path, broken=None):
    """The whole driver against a server that serves everything except the `broken` (column, format)."""
    formats = _configure_formats(monkeypatch, tmp_path)
    monkeypatch.setattr(formats, "OUT", tmp_path)
    monkeypatch.setattr(formats, "EXPORT_SVC", "maui-zoning")
    monkeypatch.setattr(formats, "EXPORT_LAYER", 2)
    sample = formats.WORK / "sample"
    sample.write_bytes(b"sample")
    for generator in ("gdal_convert", "gdal_shapefile_zip", "gdal_filegdb_zip"):
        monkeypatch.setattr(formats, generator, lambda *_args, **_kwargs: sample)
    seeded = 12

    def urlopen(request, timeout):
        url = getattr(request, "full_url", request)
        content_type, body = "application/json", b"{}"
        if url.endswith("/FeatureServer?f=json"):
            body = b'{"layers": [{"id": 0}]}'
        elif "returnCountOnly" in url:
            body = json.dumps({"count": seeded}).encode()
        elif "/export?" in url:
            if "/layers/0/" not in url or broken == ("write", url.rsplit("=", 1)[1]):
                raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)
            body = b"exported"
        elif "f=arrow" in url or "f=geobuf" in url:
            content_type = "application/geobuf" if "geobuf" in url else "application/vnd.apache.arrow.stream"
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        response.read.return_value = body
        response.headers = Message()
        response.headers["Content-Type"] = content_type
        return response

    def import_file(_path, table, _extra=None, _ctype=None):
        column, _, fmt = table.partition("_")
        lost = 4 if column == "rt" and broken == ("roundtrip", fmt) else 0
        failed = column == "f" and broken == ("read", fmt)
        return not failed, seeded - lost, fmt, ""

    monkeypatch.setattr(formats.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(formats, "import_file", import_file)
    formats.main()
    return json.loads((tmp_path / "scenarios.jsonl").read_text())


def test_core_formats_read_exported_and_reimported_pass(monkeypatch, tmp_path):
    verdict = _run_format_driver(monkeypatch, tmp_path)
    assert verdict["status"] == "pass", verdict["why"]


@pytest.mark.parametrize("fmt,name", [("csv", "CSV"), ("gpkg", "GeoPackage"), ("shapefile", "Shapefile")])
@pytest.mark.parametrize("column", ["write", "roundtrip"])
def test_a_broken_core_export_or_round_trip_fails_the_scenario(monkeypatch, tmp_path, fmt, name, column):
    verdict = _run_format_driver(monkeypatch, tmp_path, broken=(column, fmt))
    assert verdict["status"] == "fail", verdict["why"]
    assert f"{name} {column}=fail" in verdict["why"]


def test_a_gap_in_another_format_is_named_without_failing_the_scenario(monkeypatch, tmp_path):
    verdict = _run_format_driver(monkeypatch, tmp_path, broken=("read", "gpx"))
    assert verdict["status"] == "pass"
    assert "GPX read=fail" in verdict["why"]


def test_a_core_format_that_was_not_tested_fails_the_scenario(monkeypatch, tmp_path):
    formats = _configure_formats(monkeypatch, tmp_path)
    tested = [{"format": name, "read": "pass", "write": "pass", "roundtrip": "pass"}
              for name in formats.CORE_COLUMNS if name != "Shapefile"]
    assert formats.judge(tested) == ("fail", "CORE format regression: Shapefile not tested")
