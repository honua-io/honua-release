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
             id_field="storageLayerId"):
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
        return {"objectIdField": "objectid", "capabilities": capabilities}

    publication = {"serviceName": "maui-inspections", "storageMode": storage, id_field: 7}
    result = proof.verify({"data": publication}, request)
    return result, calls


def test_actual_managed_identity_is_used_and_mutation_is_read_back_then_restored():
    result, calls = exercise()
    assert result["objectIdField"] == "objectid" and result["objectId"] == 42
    assert result["mutationReadBack"] is True and result["originalNoteRestored"] is True
    assert result["geometryReadBackUnchanged"] is True
    assert len(calls) == 6 and calls[-1][1]["objectIds"] == 42


@pytest.mark.parametrize("id_field", ["storageLayerId", "layerId"])
def test_current_and_legacy_publication_handle_address_the_featureserver_layer(id_field):
    result, calls = exercise(id_field=id_field)
    assert result["layerId"] == 7
    assert {call[0] for call in calls} == {"/rest/services/maui-inspections/FeatureServer/7",
                                          "/rest/services/maui-inspections/FeatureServer/7/query",
                                          "/rest/services/maui-inspections/FeatureServer/7/applyEdits"}


def test_service_layer_index_addresses_the_featureserver_layer():
    def request(path, values, method="GET"):
        calls.append(path)
        raise StopIteration
    calls = []
    publication = {"serviceName": "maui-inspections", "storageMode": "managed",
                   "storageLayerId": 7, "serviceLayerIndex": 0}
    with pytest.raises(StopIteration):
        proof.verify({"data": publication}, request)
    assert calls == ["/rest/services/maui-inspections/FeatureServer/0"]


@pytest.mark.parametrize("index", [-1, True, "0"])
def test_invalid_service_layer_index_cannot_pass(index):
    publication = {"serviceName": "maui-inspections", "storageMode": "managed",
                   "storageLayerId": 7, "serviceLayerIndex": index}
    with pytest.raises(ValueError, match="invalid service-layer index"):
        proof.verify({"data": publication}, lambda *args, **kwargs: {})


def test_publication_without_a_handle_cannot_pass():
    with pytest.raises(ValueError, match="no positive layer id"):
        exercise(id_field="serviceLayerIndex")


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
