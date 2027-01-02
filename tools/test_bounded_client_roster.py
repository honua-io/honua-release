"""The bounded 2026.1 external-client roster joins one receipt result per row (release#346).

honua-evidence's ``client-interop-cert-v1`` normalizer narrows a receipt to
``(client_lane, client_version, surface)`` and rejects the whole receipt unless each
result's ``test_case_id`` resolves to exactly one requirement there. These tests hold
the generated denominator to that rule and prove the generator and validator fail
closed when a bounded row cannot join.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CERTIFICATION = ROOT / "certification"
CATALOG = "protocol-certification-requirements.v1.json"
ROSTER = "sources/bounded-client-roster.v1.json"
QGIS_WFS = ("QGIS", "wfs", "serve.wfs")
QGIS_WFS_TEST_ID = "client-cert/qgis/wfs/serve.wfs"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _resolve(requirements: list[dict], row: dict, test_id: str) -> list[dict]:
    return [
        candidate for candidate in requirements
        if candidate["client_lane"] == row["client_lane"]
        and candidate["client_version"] == row["client_version"]
        and candidate["surface"] == row["surface"]
        and test_id in candidate.get("test_ids", [])
    ]


def _row(catalog: dict, key: tuple[str, str, str]) -> dict:
    return next(
        row for row in catalog["requirements"]
        if (row["canonical_client"], row["surface"], row["operation"]) == key
    )


def test_every_bounded_row_resolves_exactly_one_receipt_result():
    catalog = _load(CERTIFICATION / CATALOG)
    roster = _load(CERTIFICATION / ROSTER)
    bounded = [row for row in catalog["requirements"] if row["canonical_client"] in roster["clients"]]

    addressable = [row for row in bounded if row["addressable_by_client"]]

    assert len(addressable) == len(roster["cells"]) == 50
    assert len(bounded) - len(addressable) == len(roster["not_addressable_cells"]) == 2
    for row in addressable:
        assert len(row["test_ids"]) == 1, row
        assert _resolve(catalog["requirements"], row, row["test_ids"][0]) == [row]


def test_denominator_reflects_the_qgis_and_lane_identity_rulings():
    catalog = _load(CERTIFICATION / CATALOG)
    roster = _load(CERTIFICATION / ROSTER)
    lanes = {row["client_lane"] for row in catalog["requirements"]}

    for name, client in roster["clients"].items():
        rows = [row for row in catalog["requirements"] if row["canonical_client"] == name]
        allowed = {client["client_lane"], *client.get("retained_producer_lanes", {})}
        assert {row["client_lane"] for row in rows} <= allowed, name
        assert not lanes & set(client["replaced_lanes"]), name
        if client["client_version"] is not None:
            assert {row["client_version"] for row in rows} == {client["client_version"]}, name
    assert roster["clients"]["QGIS"]["client_version"] == "3.44.x"


@pytest.fixture
def certification_copy(tmp_path: Path) -> Path:
    target = tmp_path / "certification"
    shutil.copytree(
        CERTIFICATION, target,
        ignore=shutil.ignore_patterns(
            "__pycache__", "installed-clients", "terminal-journey", "first-publication", "release-controls",
        ),
    )
    # The validator checks the certified gRPC clients against the shipped manifest.
    shutil.copy2(ROOT / "platform-manifest.yaml", tmp_path / "platform-manifest.yaml")
    return target


def _run(certification: Path, script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(certification / script)],
        cwd=certification, capture_output=True, text=True, timeout=600,
    )


def _drop_test_ids(catalog: dict) -> None:
    del _row(catalog, QGIS_WFS)["test_ids"]


def _add_second_test_id(catalog: dict) -> None:
    _row(catalog, QGIS_WFS)["test_ids"].append("CERT-CONN-01")


def _restore_per_surface_lane(catalog: dict) -> None:
    _row(catalog, ("OWSLib", "wcs", "serve.wcs"))["client_lane"] = "owslib-wcs"


def _share_a_bounded_test_id(catalog: dict) -> None:
    qgis = _row(catalog, QGIS_WFS)
    rival = dict(_row(catalog, ("OGC CITE", "wfs", "serve.wfs")))
    rival.update(client_lane=qgis["client_lane"], client_version=qgis["client_version"], test_ids=[QGIS_WFS_TEST_ID])
    catalog["requirements"].append(rival)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (_drop_test_ids, "must carry lane 'desktop-qgis' and exactly test_ids"),
        (_add_second_test_id, "must carry lane 'desktop-qgis' and exactly test_ids"),
        (_restore_per_surface_lane, "must carry lane 'py-owslib'"),
        (_share_a_bounded_test_id, "resolve to more than one requirement"),
    ],
)
def test_validator_rejects_a_bounded_row_that_cannot_join(
    certification_copy: Path, mutate: Callable[[dict], None], message: str,
):
    catalog = _load(certification_copy / CATALOG)
    mutate(catalog)
    _write(certification_copy / CATALOG, catalog)

    result = _run(certification_copy, "validate-protocol-requirements.py")

    assert result.returncode != 0
    assert message in result.stderr


def test_generator_refuses_a_bounded_row_without_a_governed_test_id(certification_copy: Path):
    roster = _load(certification_copy / ROSTER)
    roster["cells"] = [
        cell for cell in roster["cells"]
        if (cell["canonical_client"], cell["surface"], cell["operation"]) != QGIS_WFS
    ]
    _write(certification_copy / ROSTER, roster)

    result = _run(certification_copy, "generate-protocol-requirements.py")

    assert result.returncode != 0
    assert "bounded-roster requirement has no governed test ID: ('QGIS', 'wfs', 'serve.wfs')" in result.stderr


PREVIEW_CELLS = {
    ("GDAL", "ogc-api-coverages", "serve.ogc-api-coverages"),
    ("OWSLib", "ogc-api-coverages", "serve.ogc-api-coverages"),
    ("OWSLib", "ogc-api-edr", "serve.ogc-api-edr"),
    ("MapLibre GL JS", "wmts", "serve.wmts"),
    ("QGIS", "wmts", "serve.wmts"),
    ("MapLibre GL JS", "ogc", "OGC-OP-WMTS-GETCAPABILITIES-GETTILE"),
    ("QGIS", "ogc", "OGC-OP-WMTS-GETCAPABILITIES-GETTILE"),
}
GDAL_OGR_NOT_ADDRESSABLE = {
    ("GDAL/OGR", "ogc", "OGC-OP-OGC-API-FEATURES-CONFORMANCE"),
    ("GDAL/OGR", "ogc", "OGC-OP-OGC-API-FEATURES-TRANSACTIONS"),
}


def _key(value: dict) -> tuple[str, str, str]:
    return (value["canonical_client"], value["surface"], value["operation"])


def test_preview_surface_cells_are_explicit_and_carry_no_requirement():
    """release#351: Coverages, EDR and WMTS are Preview (operator amendment 2026-09-03)."""
    catalog = _load(CERTIFICATION / CATALOG)
    roster = _load(CERTIFICATION / ROSTER)
    ruling = next(ruling for ruling in roster["rulings"] if ruling["id"] == "preview-surfaces")

    assert {_key(cell) for cell in roster["preview_cells"]} == PREVIEW_CELLS
    assert set(ruling["preview_capability_keys"]) == {"serve.ogc-api-coverages", "serve.ogc-api-edr", "serve.wmts"}
    for cell in roster["preview_cells"]:
        assert cell["rationale"] and cell["decision"] and cell["target_release"] == "2026.2", cell
    assert not {_key(row) for row in catalog["requirements"]} & PREVIEW_CELLS
    assert not [
        cell for cell in roster["cells"]
        if _row(catalog, _key(cell))["capability_key"] in ruling["preview_capability_keys"]
    ]


def _preview_capabilities(roster: dict) -> set[str]:
    return set(next(
        ruling for ruling in roster["rulings"] if ruling["id"] == "preview-surfaces"
    )["preview_capability_keys"])


def test_preview_surfaces_yield_no_supported_desktop_driver_requirement():
    """R40 under release#351: no client driver, UI or scripting, gets a supported requirement on a
    Preview surface. The release gate requires every addressable supported row, so a Preview row
    there would let a capability outside the GA denominator fail the cut."""
    catalog = _load(CERTIFICATION / CATALOG)
    preview = _preview_capabilities(_load(CERTIFICATION / ROSTER))
    driver_rows = [row for row in catalog["requirements"] if "client_driver" in row]

    assert driver_rows
    assert not [
        _key(row) + (row["client_driver"],) for row in driver_rows
        if row["capability_key"] in preview and row["addressable_by_client"]
    ]
    assert not [
        _key(row) for row in driver_rows
        if row["capability_key"] in preview and row["client_driver"] == "qgis-ui"
    ]
    summary = catalog["desktop_driver_summary"]["drivers"]
    for driver in ("pyqgis", "qgis-ui"):
        assert sum(summary[driver].values()) == sum(row["client_driver"] == driver for row in driver_rows)


def test_validator_rejects_a_desktop_driver_row_on_a_preview_surface(certification_copy: Path):
    catalog = _load(certification_copy / CATALOG)
    preview_ui = dict(next(
        row for row in catalog["requirements"]
        if row.get("client_driver") == "qgis-ui" and row["capability_key"] == "serve.wms"
    ))
    preview_ui.update(capability_key="serve.wmts", surface="wmts")
    catalog["requirements"].append(preview_ui)
    _write(certification_copy / CATALOG, catalog)

    result = _run(certification_copy, "validate-protocol-requirements.py")

    assert result.returncode != 0
    assert "carries a supported requirement on Preview capability 'serve.wmts'" in result.stderr


def test_cells_no_released_client_can_exercise_are_explicit_non_addressable_rows():
    """release#359: governed rows name released clients that can exercise the operation."""
    catalog = _load(CERTIFICATION / CATALOG)
    roster = _load(CERTIFICATION / ROSTER)
    governed = {cell["test_id"] for cell in roster["cells"]}

    assert {_key(cell) for cell in roster["not_addressable_cells"]} == GDAL_OGR_NOT_ADDRESSABLE
    for cell in roster["not_addressable_cells"]:
        row = _row(catalog, _key(cell))
        assert row["addressable_by_client"] is False
        assert row["addressability_reason"] == cell["addressability_reason"]
        assert "test_ids" not in row
        assert cell["governed_by_test_id"] in governed
        assert cell["governed_by_test_id"].startswith("client-cert/qgis/")
    geoparquet = _row(catalog, ("GDAL", "geoparquet", "feature-read"))
    assert geoparquet["client_version"] == "3.13.3"
    assert geoparquet["test_ids"] == ["client-cert/gdal/geoparquet/feature-read"]


def test_candidate_capability_demotion_regenerates_the_denominator(certification_copy: Path):
    """release#351: the frozen candidate's matrix demotes Coverages, EDR and WMTS to preview."""
    matrix_path = certification_copy / "sources" / "server" / "capability-matrix.v1.json"
    matrix = _load(matrix_path)
    for capability in matrix["capabilities"]:
        if capability["key"] in {"serve.ogc-api-coverages", "serve.ogc-api-edr", "serve.wmts"}:
            count = sum(capability["maturity"].values())
            capability.update(status="preview", maturity={"preview": count})
    _write(matrix_path, matrix)
    # The release-owned protocol assignments follow the implemented surface in the same rebind.
    assignments_path = certification_copy / "sources" / "official-sdk-protocol-assignments.v1.json"
    assignments = _load(assignments_path)
    assignments["capabilities"] = [
        key for key in assignments["capabilities"]
        if key not in {"serve.ogc-api-coverages", "serve.ogc-api-edr", "serve.wmts"}
    ]
    _write(assignments_path, assignments)

    generated = _run(certification_copy, "generate-protocol-requirements.py")
    assert generated.returncode == 0, generated.stderr
    validated = _run(certification_copy, "validate-protocol-requirements.py")
    assert validated.returncode == 0, validated.stderr
    catalog = _load(certification_copy / CATALOG)
    assert not {_key(row) for row in catalog["requirements"]} & PREVIEW_CELLS


@pytest.mark.parametrize(
    "scenario",
    [
        ("live", "content-negotiation", True),
        ("preview", "content-negotiation", False),
        ("live", "shared-data-model", False),
    ],
)
def test_validator_checks_governed_negotiated_geoparquet(
    certification_copy: Path, scenario: tuple[str, str, bool],
):
    status, reason, accepted = scenario
    matrix_path = certification_copy / "sources" / "server" / "capability-matrix.v1.json"
    matrix = _load(matrix_path)
    matrix["capabilities"] = [row for row in matrix["capabilities"] if row["key"] != "format.geoparquet"]
    matrix["capabilities"].append({
        "key": "format.geoparquet",
        "status": status,
        "maturity": {},
        "noSurface": {"reasonCode": reason},
    })
    _write(matrix_path, matrix)

    generated = _run(certification_copy, "generate-protocol-requirements.py")
    assert generated.returncode == 0, generated.stderr
    validated = _run(certification_copy, "validate-protocol-requirements.py")

    if accepted:
        assert validated.returncode == 0, validated.stderr
    else:
        assert validated.returncode != 0
        assert "for 'format.geoparquet', which the pinned matrix has not implemented" in validated.stderr


def _move_cell(roster: dict, key: tuple[str, str, str], source: str, target: str, **fields) -> None:
    cell = next(cell for cell in roster[source] if _key(cell) == key)
    roster[source].remove(cell)
    roster[target].append({**cell, **fields})


def test_generator_refuses_a_governed_cell_on_a_preview_capability(certification_copy: Path):
    roster = _load(certification_copy / ROSTER)
    key = ("OWSLib", "ogc-api-edr", "serve.ogc-api-edr")
    _move_cell(roster, key, "preview_cells", "cells")
    _write(certification_copy / ROSTER, roster)
    # The pinned matrix no longer emits this Preview surface. Restore an implemented
    # source row so the refusal is the preview ruling, not a missing requirement.
    matrix_path = certification_copy / "sources" / "server" / "capability-matrix.v1.json"
    matrix = _load(matrix_path)
    capability = next(row for row in matrix["capabilities"] if row["key"] == "serve.ogc-api-edr")
    capability["status"] = "live"
    capability["maturity"] = {"implemented": sum(capability["maturity"].values())}
    _write(matrix_path, matrix)

    result = _run(certification_copy, "generate-protocol-requirements.py")

    assert result.returncode != 0
    assert f"bounded-roster cell {key} governs Preview capability 'serve.ogc-api-edr'" in result.stderr


def test_generator_refuses_to_preview_a_ga_capability(certification_copy: Path):
    roster = _load(certification_copy / ROSTER)
    _move_cell(roster, QGIS_WFS, "cells", "preview_cells", capability_key="serve.wfs")
    _write(certification_copy / ROSTER, roster)

    result = _run(certification_copy, "generate-protocol-requirements.py")

    assert result.returncode != 0
    assert "which the preview-surfaces ruling does not make Preview" in result.stderr


def test_validator_rejects_a_requirement_for_a_preview_cell(certification_copy: Path):
    catalog = _load(certification_copy / CATALOG)
    rival = dict(_row(catalog, QGIS_WFS))
    rival.update(capability_key="serve.wmts", surface="wmts", operation="serve.wmts",
                 test_ids=["client-cert/qgis/wmts/serve.wmts"])
    catalog["requirements"].append(rival)
    _write(certification_copy / CATALOG, catalog)

    result = _run(certification_copy, "validate-protocol-requirements.py")

    assert result.returncode != 0
    assert "Preview cells carry generated requirements" in result.stderr


def test_validator_rejects_a_non_addressable_cell_that_stays_addressable(certification_copy: Path):
    catalog = _load(certification_copy / CATALOG)
    key = ("GDAL/OGR", "ogc", "OGC-OP-OGC-API-FEATURES-TRANSACTIONS")
    _row(catalog, key).update(
        addressable_by_client=True, addressability_reason=None,
        test_ids=["client-cert/gdal-ogr/ogc/OGC-OP-OGC-API-FEATURES-TRANSACTIONS"],
    )
    _write(certification_copy / CATALOG, catalog)

    result = _run(certification_copy, "validate-protocol-requirements.py")

    assert result.returncode != 0
    assert f"non-addressable cell {key} must match one non-addressable requirement" in result.stderr


def test_validator_rejects_a_roster_cell_off_the_test_id_rule(certification_copy: Path):
    roster = _load(certification_copy / ROSTER)
    next(
        cell for cell in roster["cells"]
        if (cell["canonical_client"], cell["surface"], cell["operation"]) == QGIS_WFS
    )["test_id"] = "CERT-CONN-01"
    _write(certification_copy / ROSTER, roster)

    result = _run(certification_copy, "validate-protocol-requirements.py")

    assert result.returncode != 0
    assert f"must use test ID {QGIS_WFS_TEST_ID!r}" in result.stderr


def _load_cert_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, CERTIFICATION / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _supported_addressable_rows(catalog: dict, operation: str) -> list[dict]:
    return [
        row for row in catalog["requirements"]
        if row["operation"] == operation
        and row["maturity"] == "supported"
        and row["addressable_by_client"]
    ]


def test_wmts_matrix_operation_maps_to_serve_wmts_and_has_no_supported_rows():
    wmts_operation = "OGC-OP-WMTS-GETCAPABILITIES-GETTILE"
    catalog = _load(CERTIFICATION / CATALOG)
    roster = _load(CERTIFICATION / ROSTER)
    ogc_matrix = _load(CERTIFICATION / "sources/geoservices-rest/matrix/ogc.matrix.json")

    assert _supported_addressable_rows(catalog, wmts_operation) == []

    preview_wmts = [
        cell for cell in roster["preview_cells"]
        if cell["operation"] == wmts_operation
    ]
    assert {cell["canonical_client"] for cell in preview_wmts} == {"MapLibre GL JS", "QGIS"}
    assert all(cell["capability_key"] == "serve.wmts" for cell in preview_wmts)
    assert not [cell for cell in roster["cells"] if cell["operation"] == wmts_operation]

    wmts_case = next(case for case in ogc_matrix["cases"] if case["id"] == wmts_operation)
    wms_case = next(
        case for case in ogc_matrix["cases"]
        if case["id"] == "OGC-OP-WMS-GETCAPABILITIES-GETMAP-GETFEATUREINF"
    )
    generator = _load_cert_module(
        "generate_protocol_requirements", "generate-protocol-requirements.py"
    )
    assert generator.ogc_matrix_capability(wmts_case) == "serve.wmts"
    assert generator.ogc_matrix_capability(wms_case) == "serve.ogc"


def test_wmts_matrix_stays_excluded_when_server_matrix_marks_wmts_implemented(
    certification_copy: Path,
):
    wmts_operation = "OGC-OP-WMTS-GETCAPABILITIES-GETTILE"
    matrix_path = certification_copy / "sources/server/capability-matrix.v1.json"
    matrix = _load(matrix_path)
    wmts_cap = next(row for row in matrix["capabilities"] if row["key"] == "serve.wmts")
    wmts_cap["status"] = "live"
    wmts_cap["maturity"] = {"implemented": 1}
    _write(matrix_path, matrix)

    generated = _run(certification_copy, "generate-protocol-requirements.py")
    assert generated.returncode == 0, generated.stderr
    regenerated = _load(certification_copy / CATALOG)
    assert _supported_addressable_rows(regenerated, wmts_operation) == []

    roster_path = certification_copy / ROSTER
    roster = _load(roster_path)
    key = ("QGIS", "ogc", wmts_operation)
    _move_cell(roster, key, "preview_cells", "cells")
    _write(roster_path, roster)
    refused = _run(certification_copy, "generate-protocol-requirements.py")
    assert refused.returncode != 0
    assert f"bounded-roster cell {key} governs Preview capability 'serve.wmts'" in refused.stderr


def test_validator_rejects_non_driver_addressable_row_on_preview_capability():
    catalog = copy.deepcopy(_load(CERTIFICATION / CATALOG))
    roster = _load(CERTIFICATION / ROSTER)
    cite_template = copy.deepcopy(
        next(row for row in catalog["requirements"] if row["client_lane"] == "cite-ogc")
    )
    cite_template["capability_key"] = "serve.wmts"
    cite_template["operation"] = "OGC-OP-WMTS-GETCAPABILITIES-GETTILE"
    catalog["requirements"].append(cite_template)

    validator = _load_cert_module(
        "validate_protocol_requirements", "validate-protocol-requirements.py"
    )
    with pytest.raises(ValueError, match="preview-surfaces ruling"):
        validator.validate_desktop_clients(catalog, roster)


def test_experimental_status_with_implemented_maturity_excluded_from_catalog():
    generator = _load_cert_module(
        "generate_protocol_requirements", "generate-protocol-requirements.py"
    )
    for status in ("experimental", "preview", "deferred", "internal", "roadmap", " Experimental "):
        entry = {"key": "serve.i3s-scene", "status": status, "maturity": {"implemented": 16}}
        assert not generator.catalog_capability_available(entry)

    catalog = _load(CERTIFICATION / CATALOG)
    supported_i3s = [
        row for row in catalog["requirements"]
        if row["capability_key"] == "serve.i3s-scene" and row.get("maturity") == "supported"
    ]
    assert supported_i3s == []

    roster = _load(CERTIFICATION / ROSTER)
    smuggled = copy.deepcopy(next(row for row in catalog["requirements"] if row["client_lane"] == "geoservices-rest-stub"))
    smuggled["capability_key"] = "serve.i3s-scene"
    smuggled["surface"] = "i3s"
    smuggled["operation"] = "serve.i3s-scene"
    catalog["requirements"].append(smuggled)
    validator = _load_cert_module(
        "validate_protocol_requirements", "validate-protocol-requirements.py"
    )
    with pytest.raises(ValueError, match="serve.i3s-scene"):
        validator.validate_desktop_clients(catalog, roster)
