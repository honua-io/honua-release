"""Forward-only GA admission rejects missing, borrowed or unstable restart evidence."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import stat
import subprocess
import threading
from urllib.parse import urlsplit

import pytest
import yaml

from compose_upgrade_forward import RESTART_CHECKS, forward_evidence
from compose_upgrade_prior import build_receipt, main
import compose_upgrade_vocabulary as vocab
from test_compose_upgrade_version import evidence, forward_observed, receipt


@pytest.mark.parametrize("check", RESTART_CHECKS)
@pytest.mark.parametrize("value", [False, None, 1, "true"])
def test_each_restart_assertion_must_be_literal_true(check, value):
    pair, phases = evidence()
    observed = forward_observed()
    observed["candidateRestart"][check] = value
    assert forward_evidence(pair, observed, phases)["status"] == "fail"


@pytest.mark.parametrize("field", ["migrationPolicy", "customerSteps", "candidateRestart"])
@pytest.mark.parametrize("value", [None, [], {}, "pass"])
def test_missing_or_malformed_forward_proof_fails_closed(field, value):
    pair, phases = evidence()
    observed = forward_observed()
    observed[field] = value
    assert forward_evidence(pair, observed, phases)["status"] == "fail"


@pytest.mark.parametrize("value", [False, None, 1, "true"])
def test_a_backup_claim_must_be_a_boolean(value):
    pair, phases = evidence()
    observed = forward_observed()
    observed["customerSteps"]["preUpgradeBackup"] = value
    assert forward_evidence(pair, observed, phases)["status"] == "fail"


def test_candidate_identity_cannot_substitute_for_restart_identity():
    pair, phases = evidence()
    del phases["restart"]
    assert forward_evidence(pair, forward_observed(), phases)["status"] == "fail"


@pytest.mark.parametrize("field,value", [("imageID", "wrong"), ("platform", "linux/arm64"),
                                         ("imageVersion", "2026.1.0-rc.2"), ("runtimeIdentity", {})])
def test_restart_must_run_the_same_candidate_with_its_ga_version(field, value):
    pair, phases = evidence()
    phases["restart"][field] = value
    assert forward_evidence(pair, forward_observed(), phases)["status"] == "fail"


def test_valid_restart_passes_and_missing_restart_demotes_an_otherwise_valid_receipt():
    pair, phases = evidence()
    assert receipt(pair, phases)["forwardEvidence"]["status"] == "pass"
    del phases["restart"]
    result = receipt(pair, phases)
    assert result["status"] == "fail"
    assert result["why"].startswith("forward upgrade refused:")
    assert result["versionEvidence"]["status"] == "pass"


def test_non_ga_policy_and_existing_failure_are_preserved():
    pair, phases = evidence()
    assert receipt(pair, phases, status="blocked")["status"] == "blocked"
    assert receipt(pair, phases, status="fail")["status"] == "fail"
    pair.pop("candidate_version")
    assert forward_evidence(pair, {}, {})["status"] == "not-applicable"


@pytest.mark.parametrize("fault,reason", [
    ("none", ""), ("start", "restart failed"), ("ready", "did not become ready"),
    ("identity", "identity changed"), ("capture", "could not capture"),
    ("restart-journal-change", "changed migration journal"),
    ("restart-row-change", "changed seeded rows"), ("services", "preserved resources"),
    ("maps", "preserved resources"), ("credentials", "preserved resources"),
    ("vocabulary", "preserved resources"),
])
def test_actual_shell_restart_control_flow_rejects_state_and_resource_faults(tmp_path, fault, reason):
    harness = (Path(__file__).resolve().parents[1] / "e2e/harness/upgrade-chaos.sh").read_text()
    function = harness.split("cu_verify_restart() {", 1)[1].split("\n}\n", 1)[0]
    (tmp_path / "before-journal").write_text("existing migration\n")
    (tmp_path / "before-rows").write_text("existing checksum\n")
    # Stub external Docker/API boundaries; execute the real orchestration, cmp and fault injection.
    script = r'''
set -u
OUT=$1
FAULT=$2
COMPOSE_FAULT=$FAULT
CU_RESTART_READY=false CU_RESTART_IDENTITY=false CU_RESTART_JOURNAL=false
CU_RESTART_ROWS=false CU_RESTART_PRESERVATION=false
stop_server() { echo stop >> "$OUT/calls"; }
cu_start_server() { echo "start:$1" >> "$OUT/calls"; [ "$FAULT" != start ]; }
cu_wait_ready() { [ "$FAULT" != ready ]; }
cu_identity() { echo "$1:$2" >> "$OUT/calls"; [ "$FAULT" != identity ]; }
cu_fail() { echo "$1" > "$OUT/failure"; return 1; }
db_exec() { echo changed > "$OUT/row-fault"; }
capture_state() {
  [ "$FAULT" != capture ] || return 1
  cp "$OUT/before-journal" "$1"
  cp "$OUT/before-rows" "$2"
  [ ! -f "$OUT/row-fault" ] || echo changed > "$2"
  return 0
}
cu_services() { echo "services:$1" >> "$OUT/calls"; [ "$FAULT" != services ]; }
cu_maps() { echo "maps:$1" >> "$OUT/calls"; [ "$FAULT" != maps ]; }
cu_credentials() { echo "credentials:$1" >> "$OUT/calls"; [ "$FAULT" != credentials ]; }
cu_vocabulary() { echo "vocabulary:$1" >> "$OUT/calls"; [ "$FAULT" != vocabulary ]; }'''
    script += "\ncu_verify_restart() {" + function + "\n}\n"
    script += 'cu_verify_restart candidate-digest "$OUT/before-journal" "$OUT/before-rows"\n'
    result = subprocess.run(["bash", "-c", script, "restart-test", str(tmp_path), fault], capture_output=True, text=True)
    if reason:
        assert result.returncode != 0, result.stderr
        assert reason in (tmp_path / "failure").read_text()
    else:
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "calls").read_text().splitlines() == [
            "stop", "start:candidate-digest", "restart:candidate-digest", "services:verify", "maps:verify", "credentials:verify", "vocabulary:verify"]


@pytest.mark.parametrize("restart_present", [True, False])
def test_receipt_command_loads_restart_identity_and_does_not_borrow_rollback(tmp_path, restart_present):
    pair, phases = evidence()
    valid = receipt(pair, phases)
    for name, value in (("pair", pair), ("observed", valid["observed"]),
                        ("compose-candidate-identity", phases["candidate"]),
                        ("compose-rollback-identity", phases["restart"])):
        (tmp_path / f"{name}.json").write_text(json.dumps(value))
    if restart_present:
        (tmp_path / "compose-restart-identity.json").write_text(json.dumps(phases["restart"]))
    output = tmp_path / "receipt.json"
    assert main(["receipt", "--pair", str(tmp_path / "pair.json"), "--scenario", "normal",
                 "--status", "pass", "--observed", str(tmp_path / "observed.json"),
                 "--phase-dir", str(tmp_path), "--output", str(output)]) == 0
    result = json.loads(output.read_text())
    assert result["forwardEvidence"]["status"] == ("pass" if restart_present else "fail")
    assert result["status"] == ("pass" if restart_present else "fail")
    assert "rollback" not in result["phases"]


def vocabulary_proof():
    return {
        "schema": 1, "status": "pass", "service": "e2e", "layerId": 9,
        "counts": {"objects": 9, "layers": 9, "objectStorageBindings": 9},
        "checks": dict.fromkeys(vocab.CHECKS, True),
        "metadataSnapshotSha256": "a" * 64, "styleSnapshotSha256": "b" * 64,
    }


def _db_snapshot():
    return {
        "schemaVersions": {"totalRows": 237, "distinctScripts": 237, "hasVocabularyMigration": True},
        "views": dict.fromkeys(vocab.REQUIRED_VIEWS, True),
        "historyFunctionExists": True,
        "counts": {
            "objects": 9, "resources": 9, "distinctObjects": 9,
            "layers": 9, "publications": 9, "distinctLayers": 9,
            "objectStorageBindings": 9, "storageBindings": 9, "distinctBindings": 9,
        },
        "historyAliasCheck": {
            "canonicalOnlyCount": 3, "dualAliasCount": 3,
            "dualAliasKinds": list(vocab.EXPECTED_DUAL_ALIAS_KINDS),
        },
    }


def _normalize_layer_style(layer_id: int, doc: dict) -> dict | None:
    layers = doc.get("layers")
    source_id = f"layer-{layer_id}"
    if doc.get("version") != 8 or not isinstance(layers, list) or not layers:
        return None
    if not any(isinstance(item, dict) and item.get("source") == source_id and item.get("source-layer") == "layer"
               for item in layers):
        return None
    normalized = deepcopy(doc)
    sources = normalized.setdefault("sources", {})
    sources[source_id] = {"type": "vector", "tiles": [f"/tiles/{layer_id}/{{z}}/{{x}}/{{y}}.mvt"],
                          "minzoom": 0, "maxzoom": 22}
    return normalized


def _make_vocabulary_handler(state: dict):
    secret = state["secret"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _respond(self, code: int, payload: dict):
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_PUT(self):
            if self.headers.get("X-API-Key") != secret:
                return self._respond(401, {"error": "unauthorized"})
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            normalized = _normalize_layer_style(9, body.get("mapLibreStyle") or {})
            if normalized is None:
                return self._respond(400, {"detail": "MapLibre style invalid for Honua layer source"})
            state["style"] = normalized
            data = {"mapLibreStyle": state["style"], "styleVersion": state["styleVersion"],
                    "changeSummary": body.get("changeSummary")}
            self._respond(state["status"], {"data": data})

        def do_GET(self):
            if self.headers.get("X-API-Key") != secret:
                return self._respond(401, {"error": "unauthorized"})
            path = urlsplit(self.path).path
            if path.endswith("/style"):
                payload = {"data": {"mapLibreStyle": state["style"], "styleVersion": state["styleVersion"],
                                    "changeSummary": vocab.STYLE_CHANGE_SUMMARY}}
            elif path.endswith("/FeatureServer/9"):
                payload = state["layer"]
            else:
                payload = state["catalog"]
            self._respond(state["status"], payload)

    return Handler


@pytest.fixture
def vocabulary_server():
    state = {
        "secret": "vocab-probe-secret", "status": 200, "styleVersion": 1,
        "style": deepcopy(vocab.style_payload(9)["mapLibreStyle"]),
        "catalog": {"serviceName": "e2e", "layers": [{"id": 9, "name": "e2e_src_fs"}]},
        "layer": {"id": 9, "name": "e2e_src_fs", "type": "Feature Layer", "geometryType": "esriGeometryPoint",
                  "spatialReference": {"wkid": 4326}, "objectIdField": "objectid",
                  "fields": [{"name": "objectid", "type": "esriFieldTypeOID"}]},
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_vocabulary_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["base"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


def test_vocabulary_probe_cli_seed_and_verify_round_trip(vocabulary_server, tmp_path, monkeypatch):
    manifest, db_file, state_file, receipt_file = (
        tmp_path / name for name in ("manifest.json", "db.json", "state.json", "receipt.json")
    )
    manifest.write_text(json.dumps({"slice1": {"e2e_src_fs": {"service": "e2e", "layerId": 9}}}))
    db_file.write_text(json.dumps(_db_snapshot()))
    monkeypatch.setenv("E2E_BASE", vocabulary_server["base"])
    monkeypatch.setenv("E2E_API_KEY", vocabulary_server["secret"])
    common = ["--state", str(state_file), "--manifest", str(manifest),
              "--db-snapshot", str(db_file), "--receipt", str(receipt_file)]
    assert vocab.main(["seed", *common]) == 0
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    assert json.loads(receipt_file.read_text())["status"] == "fail"
    assert vocab.main(["verify", *common]) == 0
    verified = json.loads(receipt_file.read_text())
    assert verified["status"] == "pass" and verified["counts"] == {"objects": 9, "layers": 9, "objectStorageBindings": 9}
    assert vocabulary_server["secret"] not in receipt_file.read_text()

    vocabulary_server["style"]["version"] = 7
    assert vocab.main(["verify", *common]) == 1
    assert json.loads(receipt_file.read_text())["status"] == "fail"
    assert vocabulary_server["secret"] not in receipt_file.read_text()


@pytest.mark.parametrize("damage,pattern", [
    ("dup-schema", "duplicate script rows"),
    ("missing-186", "186_ExpandMetadataV2Vocabulary.sql"),
    ("missing-view", "vocabulary views are missing"),
    ("missing-fn", "metadata_v2_history_items function is missing"),
    ("alias-dup", "alias deduplication"),
    ("parity", "parity mismatch"),
    ("dup-rows", "duplicate rows"),
])
def test_vocabulary_db_snapshot_rejects_schema_or_duplicate_defects(damage, pattern):
    snap = _db_snapshot()
    if damage == "dup-schema":
        snap["schemaVersions"]["totalRows"] = 238
    elif damage == "missing-186":
        snap["schemaVersions"]["hasVocabularyMigration"] = False
    elif damage == "missing-view":
        snap["views"]["metadata_v2_layers_idx"] = False
    elif damage == "missing-fn":
        snap["historyFunctionExists"] = False
    elif damage == "alias-dup":
        snap["historyAliasCheck"]["dualAliasCount"] = 5
    elif damage == "parity":
        snap["counts"]["objects"] = 8
    else:
        snap["counts"]["distinctLayers"] = 8
    with pytest.raises(vocab.ProbeError, match=pattern):
        vocab.validate_db_snapshot(snap)


def test_vocabulary_evidence_demotes_missing_or_failed_proof_and_brackets_workflow():
    pair, phases = evidence()
    base = receipt(pair, phases)
    assert base["vocabularyEvidence"]["status"] == "pass"
    bad_observed = {**base["observed"], "vocabulary": {"schema": 1, "status": "fail"}}
    demoted = build_receipt(pair, scenario="normal", status="pass", why="ok", observed=bad_observed,
                            phases=phases, harness={}, run="run", commit="commit")
    assert demoted["status"] == "fail"
    assert demoted["why"].startswith("vocabulary metadata preservation refused:")
    assert vocab.vocabulary_evidence({"candidate_version": "2026.1.0-rc.2"}, {})["status"] == "not-applicable"

    workflow = yaml.safe_load(Path(".github/workflows/gate-upgrade.yml").read_text())
    smoke = next(step for step in workflow["jobs"]["compose-upgrade"]["steps"] if step.get("id") == "smoke")
    assert smoke["env"]["COMPOSE_UPGRADE_VOCABULARY_PROOF"] == "${{ steps.pair.outputs.candidate_version == '2026.1.0' }}"
    shell = Path("e2e/harness/upgrade-chaos.sh").read_text()
    assert 'rm -rf -- "$CU_VOCABULARY_STATE"' in shell
    rollback_fn = shell.split("run_compose_upgrade_rollback() {", 1)[1]
    assert rollback_fn.index("cu_vocabulary seed ||") < rollback_fn.index('cu_identity candidate "$upgrade_image"')
    assert rollback_fn.index('cu_identity candidate "$upgrade_image"') < rollback_fn.index("cu_vocabulary verify ||")
    assert "metadata_v2_objects_idx" in vocab.DB_SNAPSHOT_SQL
    assert "metadata_v2_layers_idx" in vocab.DB_SNAPSHOT_SQL
    assert "metadata_v2_object_storage_bindings_idx" in vocab.DB_SNAPSHOT_SQL
    assert "metadata_v2_history_items" in vocab.DB_SNAPSHOT_SQL
