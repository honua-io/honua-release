"""Tests for the Phase 1 SDK x Protocol matrix orchestrator and catalog."""
import json
from pathlib import Path

import pytest
import yaml

import sdk_matrix as matrix
from nightly_receipts import ApiError

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "certification/sdk-matrix/targets.v1.json"
MANIFEST_PATH = ROOT / "platform-manifest.yaml"
WORKFLOW_PATH = ROOT / ".github/workflows/gate-sdk-matrix.yml"

PINNED_SHA = "7" * 40
TRUNK_SHA = "9" * 40
PINNED_DIGEST = "sha256:" + ("a" * 64)
TRUNK_DIGEST = "sha256:" + ("b" * 64)
PINNED_IMAGE = f"ghcr.io/honua-io/honua-server@{PINNED_DIGEST}"
TRUNK_IMAGE = f"ghcr.io/honua-io/honua-server@{TRUNK_DIGEST}"
CUT_AT = "2026-11-30T00:00:00Z"


def sample_manifest():
    return {
        "components": {
            "honua-server": {
                "image": PINNED_IMAGE,
                "sha": PINNED_SHA,
                "digest": PINNED_DIGEST,
            }
        },
        "protocolCertification": {"candidateCutAt": CUT_AT},
    }


class FakeGitHub:
    def __init__(self, conclusions=None, observed=None, faults=None):
        self.conclusions = conclusions or {}
        self.observed = observed or {}
        fault_map = faults or {}
        self.fail_dispatch = set(fault_map.get("fail_dispatch") or ())
        self.stuck = set(fault_map.get("stuck") or ())
        self.dispatches = []
        self.next_id = 100

    def __call__(self, method, path, body=None):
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
            branch = row["body"]["ref"].removeprefix("refs/heads/")
            is_stuck = (row["repo"], row["workflow"]) in self.stuck
            conclusion = None if is_stuck else self.conclusions.get((row["repo"], row["workflow"]), "success")
            return {
                "id": run_id,
                "event": "workflow_dispatch",
                "path": f".github/workflows/{row['workflow']}",
                "head_branch": branch,
                "status": "in_progress" if is_stuck else "completed",
                "conclusion": conclusion,
                "html_url": f"https://github.com/{row['repo']}/actions/runs/{run_id}",
            }
        if method == "GET" and "/actions/workflows/" in path and "/runs?" in path:
            parts = path.split("/")
            repo, workflow = f"{parts[1]}/{parts[2]}", parts[5]
            return {"workflow_runs": self.observed.get((repo, workflow), [])}
        raise AssertionError(f"unexpected call: {method} {path}")


def test_real_catalog_is_valid_and_marks_mobile_and_field_experimental():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    clients = {c["id"]: c for c in matrix.validate_catalog(catalog)}
    assert {"sdk-js", "sdk-dotnet", "sdk-python"} <= set(clients)
    for ga_id in ("sdk-js", "sdk-dotnet", "sdk-python"):
        assert clients[ga_id]["tier"] == "ga"
        assert clients[ga_id]["mode"] == "dispatch"
    assert clients["honua-mobile"]["tier"] == "experimental"
    assert clients["honua-mobile"]["mode"] == "dispatch"
    assert clients["honua-field"]["tier"] == "experimental"
    assert clients["honua-field"]["mode"] == "observe"


def test_plan_builds_against_real_manifest_and_filters_scope():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    manifest = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    all_plan = matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "all"))
    ga_plan = matrix.build_plan(catalog, manifest, matrix.PlanRequest("pinned", "ga"))
    assert len(all_plan["entries"]) == 5
    assert [e["client_id"] for e in ga_plan["entries"]] == ["sdk-js", "sdk-dotnet", "sdk-python"]
    js_entry = next(e for e in ga_plan["entries"] if e["client_id"] == "sdk-js")
    assert js_entry["inputs"]["candidate_image"] == all_plan["targets"][0]["server_image"]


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


def test_shared_deadline_bounds_stalled_experimental_runs_without_failing_ga():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    trunk = matrix.ServerTarget("trunk", TRUNK_IMAGE, TRUNK_SHA, CUT_AT)
    plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("both", "all", trunk))
    api = FakeGitHub(faults={"stuck": {("honua-io/honua-mobile", "live-server-integration.yml")}})
    summary = matrix.execute_plan(api, plan, matrix.WaitConfig(timeout_seconds=0, poll_seconds=0))
    assert summary["overall_status"] == "pass"
    assert summary["counts"]["ga_passed"] == 6
    mobile_rows = [r for r in summary["results"] if r["client_id"] == "honua-mobile"]
    assert [r["conclusion"] for r in mobile_rows] == ["timeout", "timeout"]


def test_experimental_failure_is_advisory_while_ga_failure_is_blocking():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("pinned", "all"))
    api = FakeGitHub(
        conclusions={("honua-io/honua-mobile", "live-server-integration.yml"): "failure"},
        observed={("honua-io/honua-field", "ci.yml"): [{
            "id": 999, "status": "completed", "conclusion": "failure",
            "html_url": "https://github.com/honua-io/honua-field/actions/runs/999",
        }]},
    )
    summary = matrix.execute_plan(api, plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    assert summary["overall_status"] == "pass"
    assert summary["counts"]["ga_passed"] == 3
    assert summary["counts"]["experimental_warnings"] == 2
    assert len(api.dispatches) == 4  # honua-field is observe-only, never dispatched
    markdown = matrix.render_markdown(summary)
    assert "experimental (advisory)" in markdown
    assert "PASS" in markdown

    ga_fail_api = FakeGitHub(conclusions={("honua-io/honua-sdk-python", "conformance.yml"): "failure"})
    failed = matrix.execute_plan(ga_fail_api, plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    assert failed["overall_status"] == "fail"
    assert failed["counts"]["ga_failed"] == 1


def test_dispatch_error_on_experimental_does_not_abort_ga_runs():
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    plan = matrix.build_plan(catalog, sample_manifest(), matrix.PlanRequest("pinned", "all"))
    api = FakeGitHub(faults={"fail_dispatch": {("honua-io/honua-mobile", "live-server-integration.yml")}})
    summary = matrix.execute_plan(api, plan, matrix.WaitConfig(timeout_seconds=10, poll_seconds=0))
    assert summary["overall_status"] == "pass"
    mobile = next(r for r in summary["results"] if r["client_id"] == "honua-mobile")
    assert mobile["status"] == "dispatch_error"


def test_cli_plan_mode_writes_json_without_calling_github(tmp_path):
    out = tmp_path / "plan.json"
    code = matrix.main([
        "plan",
        "--catalog", str(CATALOG_PATH),
        "--manifest", str(MANIFEST_PATH),
        "--target-mode", "pinned",
        "--scope", "all",
        "--out", str(out),
    ])
    assert code == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["schema"] == "honua.sdk-matrix-plan/v1"
    assert len(doc["entries"]) == 5


def test_workflow_file_uses_typed_inputs_and_pinned_actions():
    doc = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    on = doc.get(True) or doc.get("on")
    assert "workflow_dispatch" in on
    assert "schedule" not in on
    assert "github.event.inputs.dry_run" not in WORKFLOW_PATH.read_text(encoding="utf-8")
