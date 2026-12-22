"""Tests for the SDK x Protocol matrix orchestrator, catalog, and candidate receipt."""
import hashlib
import json
from pathlib import Path

import pytest
import yaml

import sdk_matrix as matrix
import sdk_matrix_receipt as receipt_mod
from nightly_receipts import ApiError

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "certification/sdk-matrix/targets.v1.json"
MANIFEST_PATH = ROOT / "platform-manifest.yaml"
WORKFLOW_PATH = ROOT / ".github/workflows/gate-sdk-matrix.yml"

PINNED_SHA = "7" * 40
TRUNK_SHA = "9" * 40
CLIENT_SHAS = {
    "honua-sdk-js": "1" * 40,
    "honua-sdk-dotnet": "2" * 40,
    "honua-sdk-python": "3" * 40,
    "honua-mobile": "4" * 40,
    "honua-field": "5" * 40,
}
PINNED_DIGEST = "sha256:" + ("a" * 64)
TRUNK_DIGEST = "sha256:" + ("b" * 64)
PINNED_IMAGE = f"ghcr.io/honua-io/honua-server@{PINNED_DIGEST}"
TRUNK_IMAGE = f"ghcr.io/honua-io/honua-server@{TRUNK_DIGEST}"
CUT_AT = "2026-11-30T00:00:00Z"


def sample_manifest():
    return {
        "components": {
            "honua-server": {"image": PINNED_IMAGE, "sha": PINNED_SHA, "digest": PINNED_DIGEST},
            "honua-sdk-js": {
                "sha": CLIENT_SHAS["honua-sdk-js"], "artifact": "npm:@honua/sdk-js", "version": "0.5.2",
            },
            "honua-sdk-dotnet": {"sha": CLIENT_SHAS["honua-sdk-dotnet"]},
            "honua-sdk-python": {"sha": CLIENT_SHAS["honua-sdk-python"]},
        },
        "clientArtifacts": {
            "honua-sdk-js": {
                "sourceSha": CLIENT_SHAS["honua-sdk-js"], "package": "@honua/sdk-js", "version": "0.5.2",
            },
        },
        "experimental": {
            "honua-mobile": {"sha": CLIENT_SHAS["honua-mobile"]},
            "honua-field": {"sha": CLIENT_SHAS["honua-field"]},
        },
        "protocolCertification": {"candidateCutAt": CUT_AT},
    }


def lock_fixture(tmp_path):
    manifest_path = tmp_path / "platform-manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(sample_manifest()), encoding="utf-8")
    lock_path = tmp_path / "platform-lock.json"
    lock_doc = {
        "sourceInputs": {
            "platformManifest": {"sha256": "sha256:" + hashlib.sha256(manifest_path.read_bytes()).hexdigest()}
        },
        "components": {
            "honua-server": {
                "artifacts": [{
                    "kind": "image",
                    "coordinate": "ghcr.io/honua-io/honua-server",
                    "digest": PINNED_DIGEST,
                    "sourceRevision": PINNED_SHA,
                }]
            }
        },
    }
    lock_path.write_text(json.dumps(lock_doc), encoding="utf-8")
    lock_digest = "sha256:" + hashlib.sha256(lock_path.read_bytes()).hexdigest()
    return manifest_path, lock_path, lock_digest


class FakeGitHub:
    def __init__(self, conclusions=None, observed=None, faults=None):
        self.conclusions = conclusions or {}
        self.observed = observed or {}
        fault_map = faults or {}
        self.fail_dispatch = set(fault_map.get("fail_dispatch") or ())
        self.stuck = set(fault_map.get("stuck") or ())
        self.dispatches = []
        self.refs = {}
        self.next_id = 100

    def __call__(self, method, path, body=None):
        if method == "POST" and path.endswith("/git/refs"):
            repo = "/".join(path.split("/")[1:3])
            self.refs[(repo, body["ref"])] = body["sha"]
            return {"ref": body["ref"], "object": {"type": "commit", "sha": body["sha"]}}
        if method == "GET" and "/git/ref/" in path:
            parts = path.split("/")
            repo, ref = f"{parts[1]}/{parts[2]}", "refs/" + path.split("/git/ref/", 1)[1]
            sha = self.refs[(repo, ref)]
            return {"ref": ref, "object": {"type": "commit", "sha": sha}}
        if method == "POST" and path.endswith("/dispatches"):
            parts = path.split("/")
            repo, workflow = f"{parts[1]}/{parts[2]}", parts[5]
            if (repo, workflow) in self.fail_dispatch:
                raise ApiError(422, "dispatch refused")
            self.next_id += 1
            self.dispatches.append({"id": self.next_id, "repo": repo, "workflow": workflow, "body": body})
            return {"workflow_run_id": self.next_id}
        if method == "GET" and "/actions/runs/" in path:
            run_id = int(path.rsplit("/", 1)[1])
            row = next(r for r in self.dispatches if r["id"] == run_id)
            ref = row["body"]["ref"]
            branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None
            head_sha = self.refs.get((row["repo"], ref))
            is_stuck = (row["repo"], row["workflow"]) in self.stuck
            conclusion = None if is_stuck else self.conclusions.get((row["repo"], row["workflow"]), "success")
            return {
                "id": run_id,
                "event": "workflow_dispatch",
                "path": f".github/workflows/{row['workflow']}",
                "head_branch": branch,
                "head_sha": head_sha,
                "status": "in_progress" if is_stuck else "completed",
                "conclusion": conclusion,
                "html_url": f"https://github.com/{row['repo']}/actions/runs/{run_id}",
            }
        if method == "GET" and "/actions/workflows/" in path and "/runs?" in path:
            parts = path.split("/")
            repo, workflow = f"{parts[1]}/{parts[2]}", parts[5]
            return {"workflow_runs": self.observed.get((repo, workflow), [])}
        raise AssertionError(f"unexpected call: {method} {path}")


def test_real_catalog_is_valid_and_graduates_honua_field_to_preview_dispatch():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    clients = {c["id"]: c for c in matrix.validate_catalog(catalog)}
    assert {"sdk-js", "sdk-dotnet", "sdk-python"} <= set(clients)
    for ga_id in ("sdk-js", "sdk-dotnet", "sdk-python"):
        assert clients[ga_id]["tier"] == "ga"
        assert clients[ga_id]["mode"] == "dispatch"
    assert clients["honua-mobile"]["tier"] == "experimental"
    assert clients["honua-mobile"]["mode"] == "dispatch"
    assert clients["honua-field"]["tier"] == "preview"
    assert clients["honua-field"]["mode"] == "dispatch"
    assert clients["honua-field"]["workflow"] == "live-server-compat.yml"
    assert clients["honua-field"]["inputs"] == {
        "server_image": "{server_image}",
        "server_seed_ref": "{server_sha}",
    }


def test_plan_builds_against_real_manifest_in_trunk_and_pinned_client_ref_modes():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    manifest = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    all_plan = matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "all", client_ref_mode="trunk"))
    ga_plan = matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "ga", client_ref_mode="pinned"))
    assert len(all_plan["entries"]) == 5
    assert [e["client_id"] for e in ga_plan["entries"]] == ["sdk-js", "sdk-dotnet", "sdk-python"]
    assert all(e["ref"].startswith("refs/tags/nightly-candidate/") for e in ga_plan["entries"])
    pinned_all = matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "all", client_ref_mode="pinned"))
    field_entry = next(e for e in pinned_all["entries"] if e["client_id"] == "honua-field")
    assert field_entry["client_sha"] == manifest["experimental"]["honua-field"]["sha"]
    assert field_entry["ref"] == f"refs/tags/nightly-candidate/{field_entry['client_sha']}"


def test_pinned_client_ref_mode_refuses_missing_manifest_sha():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    manifest = sample_manifest()
    del manifest["experimental"]["honua-field"]["sha"]
    with pytest.raises(ValueError, match="honua-field"):
        matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "all", client_ref_mode="pinned"))


def test_plan_supports_dual_targets_and_deduplicates_matching_digest():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    trunk = matrix.ServerTarget("trunk", TRUNK_IMAGE, TRUNK_SHA, CUT_AT)
    dual = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("both", "ga", trunk))
    assert len(dual["targets"]) == 2
    assert len(dual["entries"]) == 6

    same_trunk = matrix.ServerTarget("trunk", PINNED_IMAGE, PINNED_SHA, CUT_AT)
    deduped = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("both", "ga", same_trunk))
    assert len(deduped["targets"]) == 1
    assert any("deduplicated" in note for note in deduped["notes"])


def test_plan_refuses_mutable_tag_image():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    mutable = matrix.ServerTarget("trunk", "ghcr.io/honua-io/honua-server:nightly", TRUNK_SHA, CUT_AT)
    with pytest.raises(ValueError, match="immutable image"):
        matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("trunk", "ga", mutable))


def test_pinned_target_refuses_conflicting_manifest_digest():
    bad = sample_manifest()
    bad["components"]["honua-server"]["digest"] = TRUNK_DIGEST
    with pytest.raises(ValueError, match="does not reference its own digest"):
        matrix.pinned_server_target(bad)


def test_shared_deadline_bounds_stalled_advisory_runs_without_failing_ga():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    trunk = matrix.ServerTarget("trunk", TRUNK_IMAGE, TRUNK_SHA, CUT_AT)
    plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("both", "all", trunk))
    api = FakeGitHub(faults={"stuck": {("honua-io/honua-mobile", "live-server-integration.yml")}})
    summary = matrix.execute_plan(api, plan, matrix.WaitConfig(timeout_seconds=0, poll_seconds=0))
    assert summary["overall_status"] == "pass"
    assert summary["counts"]["ga_passed"] == 6
    mobile_rows = [r for r in summary["results"] if r["client_id"] == "honua-mobile"]
    assert [r["conclusion"] for r in mobile_rows] == ["timeout", "timeout"]


def test_preview_and_experimental_failures_are_advisory_while_ga_blocks():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("pinned", "all"))
    api = FakeGitHub(
        conclusions={
            ("honua-io/honua-mobile", "live-server-integration.yml"): "failure",
            ("honua-io/honua-field", "live-server-compat.yml"): "failure",
        }
    )
    summary = matrix.execute_plan(api, plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    assert summary["overall_status"] == "pass"
    assert summary["counts"]["ga_passed"] == 3
    assert summary["counts"]["preview_total"] == 1
    assert summary["counts"]["preview_warnings"] == 1
    assert summary["counts"]["experimental_total"] == 1
    assert summary["counts"]["experimental_warnings"] == 1
    assert len(api.dispatches) == 5
    markdown = matrix.render_markdown(summary)
    assert "preview (advisory)" in markdown
    assert "experimental (advisory)" in markdown
    assert "PASS" in markdown

    ga_fail_api = FakeGitHub(conclusions={("honua-io/honua-sdk-python", "conformance.yml"): "failure"})
    failed = matrix.execute_plan(ga_fail_api, plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    assert failed["overall_status"] == "fail"
    assert failed["counts"]["ga_failed"] == 1


def test_pinned_client_ref_mode_creates_candidate_tags_and_verifies_head_sha():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("pinned", "all", client_ref_mode="pinned"))
    api = FakeGitHub()
    summary = matrix.execute_plan(api, plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    assert summary["overall_status"] == "pass"
    assert summary["client_ref_mode"] == "pinned"
    assert len(api.dispatches) == 5
    assert ("honua-io/honua-field", f"refs/tags/nightly-candidate/{CLIENT_SHAS['honua-field']}") in api.refs


def test_dispatch_error_on_advisory_client_does_not_abort_ga_runs():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("pinned", "all"))
    api = FakeGitHub(faults={"fail_dispatch": {("honua-io/honua-field", "live-server-compat.yml")}})
    summary = matrix.execute_plan(api, plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    assert summary["overall_status"] == "pass"
    field = next(r for r in summary["results"] if r["client_id"] == "honua-field")
    assert field["status"] == "dispatch_error"


def test_candidate_bound_receipt_emits_only_for_passing_pinned_candidate(tmp_path):
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    manifest_path, lock_path, lock_digest = lock_fixture(tmp_path)
    plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("pinned", "all", client_ref_mode="pinned"))
    summary = matrix.execute_plan(FakeGitHub(), plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    summary_path = tmp_path / "summary.json"
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    out_path = tmp_path / "receipt.json"

    receipt = receipt_mod.emit_receipt(
        summary_path, manifest_path, receipt_mod.ReceiptBinding(lock_path, lock_digest, out_path)
    )
    assert receipt["schema"] == "honua.sdk-matrix-receipt/v1"
    assert receipt["status"] == "PASS"
    assert receipt["serverSha"] == PINNED_SHA
    assert receipt["imageDigest"] == PINNED_DIGEST
    assert receipt["platformLockDigest"] == lock_digest
    assert receipt["clientRefMode"] == "pinned"
    assert json.loads(out_path.read_text(encoding="utf-8")) == receipt

    # Wrong lock digest refuses and writes nothing.
    bad_out = tmp_path / "bad-receipt.json"
    with pytest.raises(ValueError, match="lock"):
        receipt_mod.emit_receipt(
            summary_path, manifest_path, receipt_mod.ReceiptBinding(lock_path, "sha256:" + "0" * 64, bad_out)
        )
    assert not bad_out.exists()

    # Failing summary refuses.
    failing = {**summary, "overall_status": "fail"}
    with pytest.raises(ValueError, match="passing"):
        receipt_mod.build_receipt(failing, manifest_path, receipt_mod.ReceiptBinding(lock_path, lock_digest, bad_out))

    # Trunk-only summary refuses because pinned candidate was not exercised.
    trunk = matrix.ServerTarget("trunk", TRUNK_IMAGE, TRUNK_SHA, CUT_AT)
    trunk_plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("trunk", "ga", trunk, "pinned"))
    trunk_summary = matrix.execute_plan(FakeGitHub(), trunk_plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    with pytest.raises(ValueError, match="manifest-pinned"):
        receipt_mod.build_receipt(
            trunk_summary, manifest_path, receipt_mod.ReceiptBinding(lock_path, lock_digest, bad_out)
        )

    # Moving-trunk client_ref_mode refuses because client SHAs are not bound to the manifest.
    trunk_clients_plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("pinned", "ga", client_ref_mode="trunk"))
    trunk_clients_summary = matrix.execute_plan(FakeGitHub(), trunk_clients_plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    with pytest.raises(ValueError, match="client_ref_mode='pinned'"):
        receipt_mod.build_receipt(
            trunk_clients_summary, manifest_path, receipt_mod.ReceiptBinding(lock_path, lock_digest, bad_out)
        )

    # Mismatched client revision set refuses even when server SHA and digest match.
    drifted_results = [
        {**row, "client_sha": "f" * 40} if row["client_id"] == "sdk-js" else row
        for row in summary["results"]
    ]
    drifted_summary = {**summary, "results": drifted_results}
    with pytest.raises(ValueError, match="does not match manifest"):
        receipt_mod.build_receipt(
            drifted_summary, manifest_path, receipt_mod.ReceiptBinding(lock_path, lock_digest, bad_out)
        )


def test_cli_plan_mode_writes_json_without_calling_github(tmp_path):
    out = tmp_path / "plan.json"
    code = matrix.main([
        "plan",
        "--catalog", str(CATALOG_PATH),
        "--manifest", str(MANIFEST_PATH),
        "--target-mode", "pinned",
        "--client-ref-mode", "pinned",
        "--scope", "all",
        "--out", str(out),
    ])
    assert code == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["schema"] == "honua.sdk-matrix-plan/v1"
    assert doc["client_ref_mode"] == "pinned"
    assert len(doc["entries"]) == 5


def test_workflow_file_uses_typed_inputs_candidate_binding_and_pinned_actions():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    on = doc.get(True) or doc.get("on")
    for event in ("workflow_dispatch", "workflow_call"):
        inputs = on[event]["inputs"]
        assert "client_ref_mode" in inputs
        assert "platform_lock_digest" in inputs
        assert "candidate_ref" in inputs
    assert "schedule" not in on
    assert "github.event.inputs.dry_run" not in text
    assert "inputs.client_ref_mode == 'pinned'" in text
    assert "tools/sdk_matrix_receipt.py" in text


def test_js_matrix_labels_moving_and_published_clients_separately():
    catalog = json.loads(CATALOG_PATH.read_text())
    manifest = sample_manifest()
    component = manifest["components"]["honua-sdk-js"]
    artifact = manifest["clientArtifacts"]["honua-sdk-js"]

    def name(mode):
        plan = matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "ga", client_ref_mode=mode))
        return next(row["client_name"] for row in plan["entries"] if row["client_id"] == "sdk-js")

    assert name("trunk") == "@honua/sdk"
    assert name("pinned") == "@honua/sdk-js"
    component["artifact"] = "npm:@honua/sdk"
    with pytest.raises(ValueError, match="identity"):
        name("pinned")
    artifact["package"] = "@honua/sdk"
    with pytest.raises(ValueError, match="version"):
        name("pinned")
    artifact["version"] = component["version"] = "1.0.0-rc.1"
    assert name("pinned") == "@honua/sdk"


@pytest.mark.parametrize(("section", "field"), [
    ("components", "artifact"), ("components", "version"),
    ("clientArtifacts", "package"), ("clientArtifacts", "version"), ("clientArtifacts", "sourceSha"),
])
def test_pinned_js_requires_package_metadata(section, field):
    catalog = json.loads(CATALOG_PATH.read_text())
    manifest = sample_manifest()
    del manifest[section]["honua-sdk-js"][field]
    with pytest.raises(ValueError, match="JS"):
        matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "ga", client_ref_mode="pinned"))


@pytest.mark.parametrize("change", [
    None, {"version": "0.5.3"}, {"sourceSha": TRUNK_SHA}, {"package": "@honua/unknown"},
])
def test_pinned_js_requires_consistent_artifact(change):
    catalog = json.loads(CATALOG_PATH.read_text())
    manifest = sample_manifest()
    if change is None:
        del manifest["clientArtifacts"]
    else:
        manifest["clientArtifacts"]["honua-sdk-js"].update(change)
    with pytest.raises(ValueError, match="JS"):
        matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "ga", client_ref_mode="pinned"))


@pytest.mark.parametrize("version", ["", "^0.5.2", "v0.5.2", "0.5.2-rc.01", "00.5.2", 5])
def test_pinned_js_requires_exact_version(version):
    catalog = json.loads(CATALOG_PATH.read_text())
    manifest = sample_manifest()
    for section in ("components", "clientArtifacts"):
        manifest[section]["honua-sdk-js"]["version"] = version
    with pytest.raises(ValueError, match="version"):
        matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "ga", client_ref_mode="pinned"))
