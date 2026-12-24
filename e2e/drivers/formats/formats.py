#!/usr/bin/env python3
"""S8 — per-format import/export/roundtrip coverage. Feeds the owner's format cut.

For EACH data format, independently:
  read      : POST a sample to /api/v1/admin/import/upload -> success AND featureCount > 0
  write     : export a seeded layer to the format (only where the server has a writer)
  roundtrip : re-import the exported file -> featureCount preserved

Emits one formatCoverage[] row per format: {format, read, write, roundtrip, notes}.
Honesty (AGENTS.md): a read-only format reports write="na" / roundtrip="na" — NOT fail. A format
whose sample cannot be generated (missing GDAL driver) reports "blocked" with the reason — NOT fail.
Raster/tile formats that are not a FeatureServer-import path report "na" with a note.

The scenario fails unless every core format passes: GeoJSON on read, and CSV, GeoPackage and Shapefile
on read, write and roundtrip. The other formats are only reported.

Statuses: pass | fail | blocked | na
"""
from __future__ import annotations
import json, os, subprocess, sys, urllib.request, urllib.error, zipfile
from pathlib import Path

BASE = os.environ.get("E2E_BASE", "http://localhost:8080").rstrip("/")
KEY = os.environ.get("E2E_API_KEY", "honua-console-dev-key")
OUT = Path(os.environ.get("E2E_OUT", "out"))
FIX = Path(__file__).resolve().parents[2] / "harness" / "seed" / "fixtures" / "formats"
# Alpine-small deliberately omits Arrow/Parquet. Pin a full multi-architecture image index so a
# mutable `*-latest` update cannot silently change the format-certification surface.
GDAL_IMAGE = os.environ.get(
    "E2E_GDAL_IMAGE",
    "ghcr.io/osgeo/gdal@sha256:0569eb8e7cfb757b1866b4d4a698087d237f57087af0434bfc0266d488e55271",
)
WORK = OUT / "format-samples"
WORK.mkdir(parents=True, exist_ok=True)

# The seeded export source (service/layer published by seed.sh) for write/roundtrip checks.
EXPORT_SVC = os.environ.get("E2E_EXPORT_SERVICE", "e2e")
try:
    _sm = json.loads((OUT / "seed-manifest.json").read_text())
    EXPORT_SVC = _sm.get("service", EXPORT_SVC)
    EXPORT_LAYER = _sm.get("layers", {}).get("maui_zoning")
except Exception:
    EXPORT_LAYER = None

CORE_COLUMNS = {
    "GeoJSON": ("read",),
    "CSV": ("read", "write", "roundtrip"),
    "GeoPackage": ("read", "write", "roundtrip"),
    "Shapefile": ("read", "write", "roundtrip"),
}


def emit(fmt, read, write, roundtrip, notes=""):
    row = {"format": fmt, "read": read, "write": write, "roundtrip": roundtrip, "notes": notes}
    with (OUT / "formats.jsonl").open("a") as f:
        f.write(json.dumps(row) + "\n")
    print(f"  [fmt] {fmt:<12} read={read:<7} write={write:<4} roundtrip={roundtrip:<4} {notes}", file=sys.stderr)


def emit_scenario(sid, status, why, evidence=None):
    with (OUT / "scenarios.jsonl").open("a") as f:
        f.write(json.dumps({"scenario": sid, "status": status, "why": why, "evidence": evidence}) + "\n")
    print(f"  [{status.upper():7}] {sid}: {why}", file=sys.stderr)


def _multipart(fields, files):
    boundary = "----honuae2e7f3b"
    body = b""
    for k, v in fields.items():
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    for name, (fname, data, ctype) in files.items():
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; "
                 f"filename=\"{fname}\"\r\nContent-Type: {ctype}\r\n\r\n").encode() + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def import_file(path: Path, table: str, extra: dict | None = None, ctype="application/octet-stream"):
    """POST a file to the import endpoint. Returns (success, featureCount, detectedFormat, note)."""
    fields = {"TableName": table, "TargetSrid": "4326"}
    fields.update(extra or {})
    body, content_type = _multipart(fields, {"file": (path.name, path.read_bytes(), ctype)})
    req = urllib.request.Request(f"{BASE}/api/v1/admin/import/upload", data=body, method="POST",
                                 headers={"Content-Type": content_type, "X-API-Key": KEY})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            d = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read().decode())
        except Exception:
            return False, 0, None, f"HTTP {e.code}"
    except Exception as e:
        return False, 0, None, str(e)[:120]
    errs = d.get("validationErrors") or d.get("detail") or ""
    return bool(d.get("success")), d.get("featureCount") or 0, d.get("format"), (str(errs)[:160] if errs else "")


def get_json(path: str) -> dict:
    req = urllib.request.Request(f"{BASE}{path}", headers={"X-API-Key": KEY})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def service_layer_index() -> int:
    """The index the export and FeatureServer routes take. The seed manifest holds the storage handle,
    which numbers layers across services; the export service publishes exactly one layer."""
    (layer,) = get_json(f"/rest/services/{EXPORT_SVC}/FeatureServer?f=json")["layers"]
    return layer["id"]


def seeded_feature_count() -> int:
    return get_json(f"/rest/services/{EXPORT_SVC}/FeatureServer/{service_layer_index()}/query"
                    "?where=1%3D1&returnCountOnly=true&f=json")["count"]


def export_layer(fmt: str) -> bytes:
    url = f"{BASE}/api/v1/admin/services/{EXPORT_SVC}/layers/{service_layer_index()}/export?format={fmt}"
    req = urllib.request.Request(url, headers={"X-API-Key": KEY})
    with urllib.request.urlopen(req, timeout=60) as r:
        payload = r.read()
        if r.status != 200 or not payload:
            raise ValueError(f"HTTP {r.status} with {len(payload)}B")
        return payload


def query_binary_output(fmt: str, expected_content_type: str) -> tuple[str, str]:
    """Exercise a FeatureServer binary output format against the seeded layer."""
    if EXPORT_LAYER is None:
        return "blocked", "seed manifest does not identify the output layer"
    try:
        query = (f"{BASE}/rest/services/{EXPORT_SVC}/FeatureServer/{service_layer_index()}/query"
                 f"?where=1%3D1&outFields=*&returnGeometry=true&f={fmt}")
        req = urllib.request.Request(query, headers={"X-API-Key": KEY})
        with urllib.request.urlopen(req, timeout=60) as response:
            payload = response.read()
            content_type = response.headers.get_content_type()
    except urllib.error.HTTPError as e:
        return "fail", f"FeatureServer f={fmt} returned HTTP {e.code}"
    except Exception as e:
        return "fail", f"FeatureServer f={fmt} request failed: {str(e)[:120]}"
    if not payload:
        return "fail", f"FeatureServer f={fmt} returned an empty payload ({content_type})"
    if content_type != expected_content_type:
        return "fail", (f"FeatureServer f={fmt} content type {content_type!r}, "
                        f"expected {expected_content_type!r}; {len(payload)}B")
    return "pass", f"FeatureServer f={fmt} returned {len(payload)}B ({content_type})"


def docker_user_args() -> list[str]:
    """Preserve host-owned generated files on POSIX without breaking Docker Desktop on Windows."""
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        return ["--user", f"{os.getuid()}:{os.getgid()}"]
    return []


def gdal_convert(driver: str, out_name: str, extra_args=None) -> Path | None:
    """Convert source.geojson to `out_name` via GDAL-in-docker. Returns path or None if unavailable."""
    src = FIX / "source.geojson"
    (WORK / "source.geojson").write_bytes(src.read_bytes())
    args = ["ogr2ogr", "-f", driver, f"/d/{out_name}", "/d/source.geojson"] + (extra_args or [])
    try:
        p = subprocess.run(["docker", "run", "--rm", *docker_user_args(), "-v", f"{WORK}:/d", "-w", "/d", GDAL_IMAGE] + args,
                           capture_output=True, timeout=180)
    except Exception as e:
        print(f"    gdal unavailable: {e}", file=sys.stderr)
        return None
    out = WORK / out_name
    if p.returncode != 0:
        detail = p.stderr.decode("utf-8", "replace").strip()[-200:]
        print(f"    {driver} sample generation failed: {detail}", file=sys.stderr)
        return None
    return out if out.exists() and out.stat().st_size > 0 else None


def gdal_filegdb_zip() -> Path | None:
    """Generate Honua's documented `.gdb.zip` upload artifact with OpenFileGDB."""
    src = FIX / "source.geojson"
    (WORK / "source.geojson").write_bytes(src.read_bytes())
    gdb = WORK / "sample.gdb"
    zip_path = WORK / "sample.gdb.zip"
    try:
        p = subprocess.run(
            ["docker", "run", "--rm", *docker_user_args(),
             "-v", f"{WORK}:/d", "-w", "/d", GDAL_IMAGE,
             "ogr2ogr", "-f", "OpenFileGDB", "/d/sample.gdb", "/d/source.geojson"],
            capture_output=True,
            timeout=180,
        )
    except Exception as e:
        print(f"    FileGDB sample generation unavailable: {e}", file=sys.stderr)
        return None
    if p.returncode != 0 or not gdb.is_dir():
        detail = p.stderr.decode("utf-8", "replace").strip()[-200:]
        print(f"    OpenFileGDB sample generation failed: {detail}", file=sys.stderr)
        return None
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for part in gdb.rglob("*"):
            if part.is_file():
                archive.write(part, part.relative_to(WORK))
    return zip_path if zip_path.stat().st_size > 0 else None


def gdal_shapefile_zip() -> Path | None:
    """Shapefile is multi-file; produce a zip the importer accepts."""
    src = FIX / "source.geojson"
    (WORK / "source.geojson").write_bytes(src.read_bytes())
    script = ("ogr2ogr -f 'ESRI Shapefile' /d/shp /d/source.geojson && "
              "cd /d/shp && (command -v zip >/dev/null && zip -q ../sample_shp.zip * || true)")
    try:
        subprocess.run(["docker", "run", "--rm", *docker_user_args(),
                        "-v", f"{WORK}:/d", "-w", "/d", GDAL_IMAGE, "sh", "-c", script],
                       capture_output=True, timeout=180)
    except Exception:
        return None
    z = WORK / "sample_shp.zip"
    if z.exists() and z.stat().st_size > 0:
        return z
    # Fallback when zip is not installed in the GDAL image.
    shpdir = WORK / "shp"
    if shpdir.is_dir() and any(shpdir.iterdir()):
        with zipfile.ZipFile(z, "w") as zf:
            for p in shpdir.iterdir():
                zf.write(p, p.name)
        return z
    return None


def do_read(fmt, path, extra=None, ctype="application/octet-stream", expect=2):
    if path is None:
        return "blocked", 0, "sample unavailable (GDAL driver missing)"
    ok, cnt, det, note = import_file(path, f"f_{fmt.lower()}", extra, ctype)
    if ok and cnt >= expect:
        return "pass", cnt, f"detected={det} featureCount={cnt}"
    if ok and cnt == 0:
        return "fail", 0, f"detected={det} but 0 features imported"
    return "fail", cnt, f"detected={det} {note}"


def read_csv():
    """Committed CSV with a WKT geometry column. WKT carries no CRS, so since honua-server cac74b17
    the import refuses it with import.source_srid_required unless SourceSrid names the CRS."""
    return do_read("CSV", FIX / "sample.csv", {"SourceSrid": "4326"}, "text/csv")


def do_writer(fmt_key):
    """write + roundtrip for a server-supported export format."""
    if EXPORT_LAYER is None:
        return "fail", "na", "seed manifest does not identify the export layer"
    try:
        expected = seeded_feature_count()
        data = export_layer(fmt_key)
    except Exception as e:
        return "fail", "na", f"export failed: {str(e)[:120]}"
    ext = {"csv": "csv", "shapefile": "zip", "gpkg": "gpkg"}[fmt_key]
    exp = WORK / f"export.{ext}"
    exp.write_bytes(data)
    ok, cnt, det, note = import_file(exp, f"rt_{fmt_key}",
                                     {"SourceSrid": "4326"} if fmt_key != "gpkg" else None,
                                     "application/octet-stream")
    if ok and expected > 0 and cnt == expected:
        return "pass", "pass", f"export {len(data)}B; roundtrip featureCount={cnt}"
    return "pass", "fail", f"export {len(data)}B ok; re-import yielded {cnt} of {expected} ({note})"


def not_passing(rows, columns_of):
    return [f"{row['format']} {column}={row[column]}" for row in rows
            for column in columns_of(row["format"]) if row[column] != "pass"]


def judge(rows):
    """The scenario verdict: core formats must pass, gaps in the others are named but do not block."""
    absent = sorted(CORE_COLUMNS.keys() - {row["format"] for row in rows})
    core = [f"{name} not tested" for name in absent] + not_passing(rows, lambda name: CORE_COLUMNS.get(name, ()))
    if core:
        return "fail", f"CORE format regression: {', '.join(core)}"
    others = [row for row in rows if row["format"] not in CORE_COLUMNS]
    gaps = [gap for gap in not_passing(others, lambda _name: ("read", "write", "roundtrip")) if not gap.endswith("=na")]
    return "pass", ("core formats read, exported and re-imported; "
                    f"other formats not passing: {', '.join(gaps) or 'none'}")


def main():
    try:
        with urllib.request.urlopen(f"{BASE}/healthz/ready", timeout=5) as r:
            ready = r.status == 200
    except Exception:
        ready = False
    if not ready:
        emit_scenario("S8-format-coverage", "blocked", f"server not ready at {BASE}")
        return

    passed = 0
    # feature formats with committed / generated samples
    # GeoJSON (committed)
    r, _, n = do_read("GeoJSON", FIX / "source.geojson", ctype="application/geo+json")
    emit("GeoJSON", r, "na", "na", n); passed += r == "pass"

    # CSV (committed, WKT geometry column) — also a writer
    r, _, n = read_csv()
    w, rt, wn = do_writer("csv") if r == "pass" else ("na", "na", "read failed")
    emit("CSV", r, w, rt, f"{n} (requires SourceSrid); {wn}"); passed += r == "pass"

    # WKT (committed; requires SourceSrid)
    r, _, n = do_read("WKT", FIX / "sample.wkt", {"SourceSrid": "4326"}, "text/plain")
    emit("WKT", r, "na", "na", n + " (requires SourceSrid)"); passed += r == "pass"

    # WKB — server import does not auto-detect standalone WKB (binary or hex): surfaced gap.
    import struct
    wkb = WORK / "sample.wkb"
    def _pt(x, y):  # little-endian WKB point
        return struct.pack("<BIdd", 1, 1, x, y)
    wkb.write_bytes(_pt(-156.30, 20.80) + _pt(-156.40, 20.90))
    r, _, n = do_read("WKB", wkb, {"SourceSrid": "4326"}, "application/octet-stream", expect=1)
    emit("WKB", r, "na", "na", n + " (not auto-detected on import)")
    passed += r == "pass"

    # GeoPackage (GDAL) — also a writer
    r, _, n = do_read("GeoPackage", gdal_convert("GPKG", "sample.gpkg"), ctype="application/geopackage+sqlite3")
    w, rt, wn = do_writer("gpkg") if r == "pass" else ("na", "na", "read failed")
    emit("GeoPackage", r, w, rt, f"{n}; {wn}"); passed += r == "pass"

    # Shapefile (GDAL zip) — also a writer
    r, _, n = do_read("Shapefile", gdal_shapefile_zip(), ctype="application/zip")
    w, rt, wn = do_writer("shapefile") if r == "pass" else ("na", "na", "read failed")
    emit("Shapefile", r, w, rt, f"{n}; {wn}"); passed += r == "pass"

    # Esri JSON — committed FeatureSet; server import does not auto-detect it (parsed as GeoJSON): gap.
    r, _, n = do_read("EsriJSON", FIX / "sample.esrijson", ctype="application/json")
    emit("EsriJSON", r, "na", "na", n + " (not auto-detected; parsed as GeoJSON)")
    passed += r == "pass"

    r, _, n = do_read("FlatGeobuf", gdal_convert("FlatGeobuf", "sample.fgb"))
    emit("FlatGeobuf", r, "na", "na", n); passed += r == "pass"

    # GPX (GDAL) — format detected but 0 features imported on this build: surfaced gap.
    r, _, n = do_read("GPX", gdal_convert("GPX", "sample.gpx", ["-dsco", "GPX_USE_EXTENSIONS=YES"]),
                      ctype="application/gpx+xml")
    emit("GPX", r, "na", "na", n); passed += r == "pass"

    r, _, n = do_read("KML", gdal_convert("KML", "sample.kml"), ctype="application/vnd.google-earth.kml+xml")
    emit("KML", r, "na", "na", n); passed += r == "pass"

    r, _, n = do_read(
        "GeoParquet",
        gdal_convert("Parquet", "sample.geoparquet", ["-lco", "GEOMETRY_ENCODING=WKB"]),
    )
    emit("GeoParquet", r, "na", "na", n + " (WKB GeoParquet upload)")
    passed += r == "pass"

    r, _, n = do_read("FileGDB", gdal_filegdb_zip())
    emit("FileGDB", r, "na", "na", n + " (.gdb.zip upload)")
    passed += r == "pass"
    arrow, note = query_binary_output("arrow", "application/vnd.apache.arrow.stream")
    emit("GeoArrow", "na", arrow, "na", note)
    geobuf, note = query_binary_output("geobuf", "application/geobuf")
    emit("GeoBuf", "na", geobuf, "na", note)

    # Tile / raster formats are not a FeatureServer feature-import path.
    emit("MVT", "na", "na", "na", "vector tile OUTPUT format, not a feature-import path")
    emit("COG", "na", "na", "na", "raster/coverage ingest, not a FeatureServer import")
    emit("PNG/JPEG/TIFF", "na", "na", "na", "raster imagery, not a feature-import path")

    rows = [json.loads(line) for line in (OUT / "formats.jsonl").read_text().splitlines()]
    emit_scenario("S8-format-coverage", *judge(rows), {"readPass": passed})


if __name__ == "__main__":
    main()
