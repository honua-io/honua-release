"""The SDK regression harness reads the candidate's publish acknowledgement under either handle name."""
import base64
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import feature_layer_index  # noqa: E402
import oracles  # noqa: E402
import regression  # noqa: E402
import test_regression as suite  # noqa: E402

FIXTURE = {
    "lifecycle": {"database": {"host": "db"}},
    "sites": {"service": "sdkreg-sites", "table": "sites", "layerName": "sites", "geometryType": "Point"},
    "area": {"service": "sdkreg-area", "table": "area", "layerName": "area", "geometryType": "Polygon"},
    "edits": {"servicePrefix": "sdkreg-edits-", "tablePrefix": "edits_", "layerName": "edits", "geometryType": "Point"},
}


class FakeApi:
    def __init__(self, field):
        self.field, self.next_id = field, 0

    def request(self, method, path, body=None):
        if path.endswith("/connections/"):
            return {"connectionId": "c1"}
        self.next_id += 1
        return {self.field: self.next_id, "serviceLayerIndex": 0} if self.field else {"serviceLayerIndex": 0}


@pytest.mark.parametrize("field", ["storageLayerId", "layerId"])
def test_publish_harness_reads_the_current_and_the_older_handle(field):
    published = regression.publish_harness(FakeApi(field), FIXTURE, ["js"], "pw")
    assert [published["sites"]["layerId"], published["area"]["layerId"], published["edits"]["js"]["layerId"]] == [1, 2, 3]


def test_publish_harness_prefers_the_current_handle():
    api = FakeApi("storageLayerId")
    request = api.request
    api.request = lambda method, path, body=None: {**request(method, path, body), "layerId": 0}
    assert regression.publish_harness(api, FIXTURE, [], "pw")["sites"]["layerId"] == 1


def test_publish_without_a_handle_fails_the_run():
    with pytest.raises(regression.RegressionError, match="returned no storage layer id and service layer index"):
        regression.publish_harness(FakeApi(None), FIXTURE, [], "pw")


def test_publish_without_a_service_layer_index_fails_the_run():
    api = FakeApi("storageLayerId")
    request = api.request
    api.request = lambda method, path, body=None: (
        request(method, path, body) if path.endswith("/connections/") else {"storageLayerId": 1}
    )
    with pytest.raises(regression.RegressionError, match="returned no storage layer id and service layer index"):
        regression.publish_harness(api, FIXTURE, [], "pw")


def test_service_layer_index_resolves_unique_int_and_rejects_bad_metadata():
    class FakeClient:
        def __init__(self, layers):
            self._layers = layers

        def feature_server(self, service):
            assert service == "sdkreg-sites"
            return self

        def metadata(self):
            return {"layers": self._layers}

    assert feature_layer_index.service_layer_index(
        FakeClient([{"id": 0, "name": "other"}, {"id": 2, "name": "sites"}]), "sdkreg-sites", "sites"
    ) == 2
    for bad in ([], [{"id": 0, "name": "sites"}, {"id": 1, "name": "sites"}], [{"id": True, "name": "sites"}], [{"id": "0", "name": "sites"}]):
        with pytest.raises(LookupError):
            feature_layer_index.service_layer_index(FakeClient(bad), "sdkreg-sites", "sites")


def _fake_python_admin(raster):
    admin = mock.Mock()
    admin.create_connection.return_value = mock.Mock(connection_id="conn-1")
    admin.test_connection.return_value = mock.Mock(is_healthy=True)
    admin.publish_layer.return_value = mock.Mock(
        storage_layer_id=42, layer_name="lifecycle", service_name="sdkreg-lifecycle-python", enabled=True
    )
    admin.list_layers.return_value = [mock.Mock(storage_layer_id=42, layer_name="lifecycle", enabled=True)]
    admin.raw.call.return_value = mock.Mock(data={
        "success": True, "rasterId": 7, "layerId": 42, "name": raster["name"],
        "srid": raster["srid"], "width": raster["width"], "height": raster["height"], "bandCount": raster["bandCount"],
    })
    admin.set_layer_enabled.return_value = mock.Mock(storage_layer_id=42, enabled=False)
    return admin


def test_python_admin_import_step_uploads_fixture_raster_via_raw_client():
    raster = suite.FIXTURE["lifecycle"]["raster"]
    plan_doc = {"baseUrl": "http://candidate.invalid", "lifecycle": {
        "connectionName": "sdkreg-python", "database": suite.FIXTURE["lifecycle"]["database"],
        "table": "sdkreg_lifecycle_python", "service": "sdkreg-lifecycle-python",
        "layerName": "lifecycle", "geometryType": "Point", "raster": raster}}
    modules = {name: mock.Mock() for name in
               ("honua_admin", "honua_admin._models", "honua_admin.raw", "honua_sdk", "honua_sdk.auth")}
    modules["honua_admin.raw"].RawRequest = lambda **kw: kw
    env = {"SDKREG_API_KEY": "test-key", "SDKREG_BEARER": "test-bearer", "SDKREG_DB_PASSWORD": "test-db"}
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(sys.modules, modules), mock.patch.dict(os.environ, env):
        path = Path(tmp) / "plan.json"
        path.write_text(json.dumps(plan_doc))
        driver = suite.load_driver("python", path)
    admin = _fake_python_admin(raster)
    with mock.patch.object(driver, "HonuaAdminClient", return_value=admin), \
            mock.patch.object(driver, "data_client") as data, \
            mock.patch.object(driver, "service_layer_index", return_value=0), \
            mock.patch.object(driver, "rows_of", return_value={"count": 2}), \
            mock.patch.object(driver, "emit") as emit:
        data.return_value.__enter__.return_value.feature_server.return_value.query.side_effect = RuntimeError("gone")
        driver.run_admin({})
    admin.raw.call.assert_called_once_with("importRasterFile", {
        "files": {"file": (raster["fileName"], base64.b64decode(raster["pngBase64"]), raster["contentType"]),
                  "worldFile": ("sdkreg-lifecycle.wld", raster["worldFileContent"].encode("utf-8"), "text/plain")},
        "data": {"layerId": "42", "name": raster["name"], "srid": str(raster["srid"])}})
    import_call = next(call for call in emit.call_args_list if call.args == ("sdk-admin-lifecycle", "import"))
    assert import_call.kwargs["observed"]["rasterId"] == 7


def test_raster_imported_oracle_checks_layer_id_and_fixture_dimensions():
    raster = suite.FIXTURE["lifecycle"]["raster"]
    valid = {"success": True, "rasterId": 5, "layerId": 42, "name": raster["name"],
             "srid": raster["srid"], "width": raster["width"], "height": raster["height"], "bandCount": raster["bandCount"]}
    assert oracles.oracle_raster_imported(valid, raster, 42)[0]
    for bad in (
        {**valid, "success": False},
        {**valid, "rasterId": 0},
        {**valid, "rasterId": True},
        {**valid, "layerId": 99},
        {**valid, "name": "other"},
        {**valid, "srid": 3857},
        {**valid, "width": 4},
        {**valid, "bandCount": 1},
    ):
        assert not oracles.oracle_raster_imported(bad, raster, 42)[0], bad
    assert not oracles.oracle_raster_imported(valid, raster, None)[0]
