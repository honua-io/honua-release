"""Exercise actual HTTP probes with a local fake public FeatureServer."""
import json
import copy
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from live_probes import ProbeTraffic, assess_traffic, readback_writes


class FeatureHandler(BaseHTTPRequestHandler):
    features = {}
    lock = threading.Lock()
    fail_reads = False
    echo_key = False
    echo_other = ''

    def log_message(self, *_args):
        pass

    def do_GET(self):
        with self.lock:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if self.fail_reads:
                body = {"error": {"code": 500}}
            elif "objectIds" in query:
                ids = [int(value) for value in query["objectIds"][0].split(',')]
                body = {"features": [{"attributes": {"objectid": oid, "note": self.features[oid]}}
                                     for oid in ids if oid in self.features]}
            else:
                body = {"count": len(self.features)}
            if self.echo_key:
                body['echo'] = self.headers.get('X-API-Key')
            if self.echo_other:
                body['other'] = self.echo_other
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        params = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        feature = json.loads(params["adds"][0])[0]
        with self.lock:
            object_id = len(self.features) + 1
            self.features[object_id] = feature["attributes"]["note"]
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"addResults": [{"success": True, "objectId": object_id}]}).encode())


def test_real_http_samples_and_missing_committed_write():
    FeatureHandler.features = {}
    FeatureHandler.fail_reads = False
    FeatureHandler.echo_key = False
    FeatureHandler.echo_other = ''
    server = ThreadingHTTPServer(("127.0.0.1", 0), FeatureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    traffic = ProbeTraffic(f"http://127.0.0.1:{server.server_port}", "/layer", "customer", "note",
                           {"x": 1, "y": 2}, interval=0.1, writer_interval=0.1)
    try:
        traffic.start()
        time.sleep(0.8)
        record = traffic.stop()
        ids = [row["object_id"] for row in record["samples"]
               if row["kind"] in ("write", "writer") and row["ok"]]
        readback = readback_writes(f"http://127.0.0.1:{server.server_port}", "/layer",
                                             "controller", "objectid", "note", ids)
        assert len(readback["responses"]) == (len(ids) + 99) // 100
        assert all(len(item["sha256"]) == 64 and "controller" not in str(item) for item in readback["responses"])
        FeatureHandler.echo_key = True
        with pytest.raises(ValueError, match='disclosed a credential'):
            readback_writes(f"http://127.0.0.1:{server.server_port}", "/layer", "controller", "objectid", "note", ids)
        FeatureHandler.echo_key = False
        FeatureHandler.echo_other = 'operator-secret-outside-environment'
        with pytest.raises(ValueError, match='disclosed a credential'):
            readback_writes(f"http://127.0.0.1:{server.server_port}", "/layer", "controller", "objectid", "note", ids,
                            sensitive_values=(FeatureHandler.echo_other,))
        FeatureHandler.echo_other = ''
        assert {row["kind"] for row in record["samples"]} == {"read", "write", "writer"}
        assert all(row["finished_at"] >= row["started_at"] for row in record["samples"])
        import base64
        lost = ids[0]
        del FeatureHandler.features[lost]
        readback_after_loss = readback_writes(f"http://127.0.0.1:{server.server_port}", "/layer",
                                              "controller", "objectid", "note", ids)
        returned_ids = {
            feature["attributes"]["objectid"]
            for entry in readback_after_loss["responses"]
            for feature in json.loads(base64.b64decode(entry["body_b64"]))["features"]
        }
        assert lost not in returned_ids
    finally:
        FeatureHandler.echo_key = False
        FeatureHandler.echo_other = ''
        server.shutdown()
        thread.join()
        server.server_close()


def _make_readback(rows, began=0.85):
    import base64
    import hashlib

    base_url, layer_path = "http://127.0.0.1:18080", "/layer"
    seen = {}
    for row in rows:
        seen.setdefault(row["object_id"], row["marker"])
    features = [{"attributes": {"objectid": oid, "note": marker}} for oid, marker in seen.items()]
    raw = json.dumps({"features": features}).encode()
    unique_ids = sorted(seen)
    return {
        "started_monotonic": began, "base_url": base_url, "layer_path": layer_path,
        "object_id_field": "objectid", "marker_field": "note",
        "responses": [{
            "object_ids": unique_ids, "observed_monotonic": began + 0.01, "method": "GET",
            "url": f"{base_url}{layer_path}/query?objectIds={','.join(map(str, unique_ids))}&outFields=objectid,note&f=json",
            "status": 200, "body_b64": base64.b64encode(raw).decode(),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }],
    }


def _synthetic_traffic():
    samples = []
    for idx, ts in enumerate((0.2, 0.3, 0.4, 0.5, 0.6, 0.7), start=1):
        base = {"ok": True, "started_monotonic": ts, "finished_monotonic": ts}
        samples.extend([
            {"kind": "read", **base},
            {"kind": "write", **base, "object_id": idx * 2 - 1, "marker": f"w-{idx}"},
            {"kind": "writer", **base, "object_id": idx * 2, "marker": f"r-{idx}"},
        ])
    record = {"complete": True, "started_monotonic": 0.1, "ended_monotonic": 0.8,
              "stop_requested_monotonic": 0.75, "interval": 0.1, "writer_interval": 0.1,
              "samples": samples}
    acked = [row for row in samples if row["kind"] in ("write", "writer")]
    return record, acked, _make_readback(acked)


def test_assess_traffic_deterministically_rejects_late_sparse_rewound_corrupt_and_incomplete():
    record, acked, readback = _synthetic_traffic()
    result = assess_traffic(record, readback)
    assert result["rpo_zero"] is True
    assert result["committed_writes"] == len(acked)

    late = copy.deepcopy(readback)
    late["started_monotonic"] = record["ended_monotonic"] + 11
    with pytest.raises(ValueError, match="late controller"):
        assess_traffic(record, late)

    sparse = copy.deepcopy(record)
    sparse["interval"] = 1
    with pytest.raises(ValueError, match="cadence"):
        assess_traffic(sparse, readback)

    reused = copy.deepcopy(record)
    reused_acked = [row for row in reused["samples"] if row["kind"] in ("write", "writer")]
    reused_acked[1]["object_id"] = reused_acked[0]["object_id"]
    reused_result = assess_traffic(reused, _make_readback(reused_acked[1:]))
    assert reused_result["lost_writes"] == [reused_acked[0]["object_id"]]
    assert reused_result["lost_write_markers"] == [
        {"object_id": reused_acked[0]["object_id"], "marker": reused_acked[0]["marker"]}]
    assert not reused_result["rpo_zero"]

    bad_hash = copy.deepcopy(readback)
    bad_hash["responses"][0]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="integrity"):
        assess_traffic(record, bad_hash)

    incomplete = copy.deepcopy(record)
    incomplete["complete"] = False
    with pytest.raises(ValueError, match="incomplete"):
        assess_traffic(incomplete, readback)


def test_missing_channel_and_duplicate_ack_fail_closed():
    def sample(kind, timestamp, **extra):
        return {"kind": kind, "ok": True, "started_monotonic": timestamp,
                "finished_monotonic": timestamp, **extra}
    # Draining in-flight requests after stop is not a missed scheduled sample.
    record = {"complete": True, "started_monotonic": 0.1, "ended_monotonic": 1.3, "stop_requested_monotonic": 0.9,
              "interval": 0.1, "writer_interval": 0.1,
              "samples": [sample("read", .2), sample("read", .4), sample("read", .6), sample("read", .8)]}
    with pytest.raises(ValueError, match="samples"):
        assess_traffic(record, {})
    for kind in ("write", "writer"):
        record["samples"].extend([sample(kind, .2, object_id=1, marker="a"), sample(kind, .4, object_id=1, marker="a"),
                                  sample(kind, .6, object_id=1, marker="a"), sample(kind, .8, object_id=1, marker="a")])
    with pytest.raises(ValueError, match="committed-write"):
        assess_traffic(record, {1: "a"})
