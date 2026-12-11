"""Controls for the live scratch-edit proof, including HTTP-200 row failures."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("verify_seed_edit", ROOT / "e2e/harness/seed/verify_edit.py")
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)


def exercise(*, storage="managed", capabilities="Query,Create,Update,Delete", success=True,
             persists=True, restores=True, changes_geometry=False, missing_geometry=False,
             id_field="serviceLayerIndex", listed=({"id": 0},)):
    calls = []
    attributes = {"objectid": 42, "id": 1, "name": "Kahului Harbor pier 2", "note": "fixture"}
    stored = dict(attributes)
    geometry = {"x": -156.475, "y": 20.899, "spatialReference": {"wkid": 4326}}

    def request(path, values, method="GET"):
        calls.append((path, values, method))
        if path.endswith("/applyEdits"):
            update = json.loads(values["updates"])[0]["attributes"]
            assert update["objectid"] == 42 and set(update) == {"objectid", "note"}
            assert method == "POST"
            if success and persists and (restores or update["note"] != attributes["note"]):
                stored.update(update)
            if changes_geometry:
                geometry["x"] += 1
            return {"updateResults": [{"objectId": 42, "success": success}]}
        if path.endswith("/query"):
            assert values["returnGeometry"] == "true"
            return {"features": [{"attributes": dict(stored),
                                   "geometry": None if missing_geometry else dict(geometry)}]}
        if path.endswith("/FeatureServer"):
            return {"layers": list(listed)}
        return {"objectIdField": "objectid", "capabilities": capabilities}

    publication = {"serviceName": "maui-inspections", "storageMode": storage}
    if id_field:
        publication[id_field] = 7
    result = proof.verify({"data": publication}, request)
    return result, calls


def test_actual_managed_identity_is_used_and_mutation_is_read_back_then_restored():
    result, calls = exercise()
    assert result["objectIdField"] == "objectid" and result["objectId"] == 42
    assert result["mutationReadBack"] is True and result["originalNoteRestored"] is True
    assert result["geometryReadBackUnchanged"] is True
    assert len(calls) == 6 and calls[-1][1]["objectIds"] == 42


def test_service_layer_index_addresses_the_featureserver_layer():
    result, calls = exercise()
    assert result["layerId"] == 7
    assert {call[0] for call in calls} == {"/rest/services/maui-inspections/FeatureServer/7",
                                          "/rest/services/maui-inspections/FeatureServer/7/query",
                                          "/rest/services/maui-inspections/FeatureServer/7/applyEdits"}


@pytest.mark.parametrize("id_field", [None, "storageLayerId"])
def test_without_an_index_the_single_listed_service_layer_is_used(id_field):
    result, calls = exercise(id_field=id_field)
    assert result["layerId"] == 0
    assert calls[0][0] == "/rest/services/maui-inspections/FeatureServer"
    assert calls[1][0] == "/rest/services/maui-inspections/FeatureServer/0"


@pytest.mark.parametrize("listed", [(), ({"id": 0}, {"id": 1}), ({"id": True},)])
def test_publication_without_one_service_layer_cannot_pass(listed):
    with pytest.raises(ValueError, match="exactly one FeatureServer layer|no service layer index"):
        exercise(id_field=None, listed=listed)


@pytest.mark.parametrize("kwargs", [{"storage": "source"}, {"capabilities": "Query"},
                                   {"success": False}, {"persists": False}, {"restores": False},
                                   {"changes_geometry": True}, {"missing_geometry": True}])
def test_bad_publication_metadata_row_verdict_or_readback_cannot_pass(kwargs):
    with pytest.raises(ValueError):
        exercise(**kwargs)


def test_current_sample_placeholder_binds_to_seeded_zoning():
    path = ROOT / "certification/executable-docs/vars/honua-samples-samples-hello-featureserver-rest-readme.json"
    substitutions = json.loads(path.read_text(encoding="utf-8"))["substitute"]
    assert substitutions["your-feature-service"]["value"] == "{fixture.featureService}"
    command = "export HONUA_SAMPLE_SERVICE=your-feature-service"
    for literal, replacement in substitutions.items():
        command = command.replace(literal, replacement["value"].replace("{fixture.featureService}", "maui-zoning"))
    assert command == "export HONUA_SAMPLE_SERVICE=maui-zoning"
