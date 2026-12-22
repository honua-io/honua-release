import json
from pathlib import Path

import pytest
import yaml

import upgrade_trunk_pair as pair
from digests import sha256_digest

A, B, C = "a" * 40, "b" * 40, "c" * 40
HELM = "d" * 40


def manifest(sha, digest_char, schema, *, amd64=True, helm=HELM):
    server = {"sha": sha, "image": f"ghcr.io/honua-io/honua-server:nightly-{sha[:7]}",
              "digest": "sha256:" + digest_char * 64, "dbSchema": str(schema)}
    if amd64:
        server["platformDigests"] = {"amd64": "sha256:" + digest_char * 63 + "0"}
    return {"components": {"honua-server": server, "honua-helm": {"sha": helm}}}


def test_previous_pin_skips_history_entries_with_the_candidates_own_server():
    candidate = manifest(C, "c", 128)
    history = [("1" * 40, manifest(C, "c", 128)), ("2" * 40, {"components": {}}),
               ("3" * 40, manifest(B, "b", 125)), ("4" * 40, manifest(A, "a", 106))]
    out = pair.resolve(candidate, yaml.safe_dump(candidate).encode(), history=history)
    assert out["ready"] == "1" and out["prior_source"] == "trunk-candidate"
    assert out["prior_source_revision"] == B and out["candidate_source_revision"] == C
    assert out["prior"].startswith("ghcr.io/honua-io/honua-server@sha256:")
    assert ":nightly" not in out["prior"] and ":nightly" not in out["candidate"]
    assert out["prior_schema"] == "125" and out["candidate_schema"] == "128"
    assert out["prior_selected_from"].startswith("platform-manifest.yaml@" + "3" * 40)
    assert out["helm_sha"] == HELM and out["prior_helm_sha"] == HELM and out["cross"] == "yes"


def test_prior_installs_with_the_chart_its_own_manifest_pinned():
    prior = manifest(A, "a", 106, amd64=False, helm="e" * 40)
    out = pair.resolve(manifest(C, "c", 128), b"c", prior_manifest=prior, prior_bytes=b"p")
    assert out["prior_helm_sha"] == "e" * 40 and out["helm_sha"] == HELM
    no_helm = {"components": {"honua-server": prior["components"]["honua-server"]}}
    assert pair.resolve(manifest(C, "c", 128), b"c", prior_manifest=no_helm, prior_bytes=b"p")["prior_helm_sha"] == HELM


def test_candidate_uses_the_amd64_child_and_falls_back_to_the_index_digest():
    with_child = pair.server_identity(manifest(C, "c", 128), "m")
    assert with_child["reference"].endswith("c" * 63 + "0")
    index_only = pair.server_identity(manifest(A, "a", 106, amd64=False), "m")
    assert index_only["reference"] == "ghcr.io/honua-io/honua-server@sha256:" + "a" * 64


def test_explicit_prior_manifest_is_labelled_and_its_bytes_bind_the_identity_digest():
    prior = manifest(A, "a", 106, amd64=False)
    prior_bytes = yaml.safe_dump(prior).encode()
    candidate = manifest(C, "c", 128)
    out = pair.resolve(candidate, b"candidate", prior_manifest=prior, prior_bytes=prior_bytes,
                       prior_label="honua-2026.1 pre-release snapshot")
    assert out["prior_selected_from"] == "honua-2026.1 pre-release snapshot"
    assert out["prior_manifest_digest"] == sha256_digest(prior_bytes)
    assert out["candidate_manifest_digest"] == sha256_digest(b"candidate")


@pytest.mark.parametrize("prior, message", [
    (manifest(A, "a", 130), "newer than candidate"),
    ({"components": {"honua-server": {"sha": A, "image": "ghcr.io/x/y:latest", "dbSchema": "1"}}},
     "no immutable image digest"),
    ({"components": {"honua-server": {"sha": "short", "digest": "sha256:" + "a" * 64}}}, "full commit sha"),
])
def test_unusable_pairs_refuse(prior, message):
    with pytest.raises(pair.PairError, match=message):
        pair.resolve(manifest(C, "c", 128), b"c", prior_manifest=prior, prior_bytes=b"p")


def test_same_server_is_not_a_cross_release_pair():
    out = pair.resolve(manifest(C, "c", 128), b"c", prior_manifest=manifest(C, "c", 128), prior_bytes=b"p")
    assert out["cross"] == "no"


def test_resolve_cli_reports_unavailable_as_ready_zero(tmp_path, capsys):
    (tmp_path / "m.yaml").write_text(yaml.safe_dump(manifest(C, "c", 128)))
    assert pair.main(["resolve", "--candidate-manifest", str(tmp_path / "m.yaml"),
                      "--prior-manifest", str(tmp_path / "missing.yaml"), "--prior-label", "honua-2026.1"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "ready=0" and out[1].startswith("why=trunk-candidate pair unavailable")


def test_receipt_is_never_a_certified_release_pair_and_keeps_the_signed_lock_blocked(tmp_path):
    values = pair.resolve(manifest(C, "c", 128), b"c", prior_manifest=manifest(A, "a", 106), prior_bytes=b"p")
    (tmp_path / "pair.json").write_text(json.dumps(values))
    (tmp_path / "observed.json").write_text(json.dumps({"observedSchema": "128"}))
    (tmp_path / "install-identity.json").write_text(json.dumps({"imageID": "x"}))
    out = tmp_path / "receipt.json"
    assert pair.main(["receipt", "--pair", str(tmp_path / "pair.json"), "--scenario", "normal",
                      "--status", "pass", "--why", "ok", "--signed-lock-why", "no signed prior lock",
                      "--observed", str(tmp_path / "observed.json"), "--phase-dir", str(tmp_path),
                      "--output", str(out)]) == 0
    receipt = json.loads(out.read_text())
    assert receipt["schema"] == pair.SCHEMA
    assert receipt["priorSource"] == "trunk-candidate" and receipt["certifiedReleasePair"] is False
    assert receipt["signedLockRequirement"] == {"status": "blocked", "why": "no signed prior lock"}
    assert receipt["status"] == "pass" and receipt["phases"] == {"install": {"imageID": "x"}}
    assert receipt["prior"]["sourceRevision"] == A and receipt["candidate"]["sourceRevision"] == C


def test_receipt_normalises_unknown_status_to_fail(tmp_path):
    receipt = pair.build_receipt({}, scenario="normal", status="weird", why="", signed_lock_why="x",
                                 observed={}, phases={}, run="", commit="")
    assert receipt["status"] == "fail"


def test_workflow_reports_advisory_fragments_for_signed_and_discovered_pairs():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/gate-upgrade.yml"
    steps = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["kind-upgrade"]["steps"]
    fallback = next(step for step in steps if step.get("id") == "fallback")
    assert fallback["if"] == "steps.images.outputs.verified != '1' || matrix.pair == 'trunk-candidate'"
    assert "python tools/upgrade_trunk_pair.py select-release" in fallback["run"]
    assert 'ARGS=(--prior-source "$PAIR")' in fallback["run"]
    signed = next(step for step in steps if step.get("name") == "Emit fragment")
    assert signed["if"] == "always() && matrix.pair == 'published-release'"
    assert signed["with"]["gate"] == "upgrade-kind-smoke-${{ matrix.scenario }}"
    discovered = next(step for step in steps if step.get("name") == "Emit pair fragment")
    assert discovered["if"] == "always() && (matrix.pair == 'trunk-candidate' || steps.images.outputs.verified != '1')"
    assert discovered["with"]["gate"] == "upgrade-kind-${{ matrix.pair }}-${{ matrix.scenario }}"
    report = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["report"]
    assert "upg*-gate-fragment-*" in str(report)


def test_select_release_takes_the_newest_published_honua_release_and_labels_prereleases():
    releases = [
        {"tag_name": "honua-2026.1", "published_at": "2026-08-20T16:49:02Z", "prerelease": True, "html_url": "u1"},
        {"tag_name": "honua-2026.2", "published_at": "2026-12-01T00:00:00Z", "draft": True},
        {"tag_name": "sdk-v1", "published_at": "2026-12-02T00:00:00Z"},
    ]
    assert pair.select_release(releases) == {"tag": "honua-2026.1", "url": "u1", "prerelease": True}
    with pytest.raises(pair.PairError, match="no published honua-"):
        pair.select_release([{"tag_name": "honua-x", "draft": True, "published_at": "2026-01-01T00:00:00Z"}])


def test_published_release_pair_names_the_customer_public_reference():
    prior = manifest(A, "a", 106, amd64=False, helm="e" * 40)
    out = pair.resolve(manifest(C, "c", 128), b"c", prior_manifest=prior, prior_bytes=b"p",
                       prior_source="published-release",
                       release={"tag": "honua-2026.1", "url": "https://example/rel", "prerelease": True})
    assert out["prior_source"] == "published-release" and out["release_tag"] == "honua-2026.1"
    assert out["release_prerelease"] == "true"
    assert out["prior_public_reference"] == "ghcr.io/honua-io/honua-server@sha256:" + "a" * 64
    assert out["prior_release_named_tag"] == "ghcr.io/honua-io/honua-server:nightly-" + A[:7]
    assert out["prior"] == "ghcr.io/honua-io/honua-server@sha256:" + "a" * 64 and out["prior_helm_sha"] == "e" * 40
    with pytest.raises(pair.PairError, match="needs the release"):
        pair.resolve(manifest(C, "c", 128), b"c", prior_source="published-release", history=[])


def test_receipts_say_which_pair_certifies_the_customer_path():
    published = pair.build_receipt({"prior_source": "published-release", "prior_public_reference": "ref@sha256:x",
                                    "release_tag": "honua-2026.1", "release_prerelease": "true"},
                                   scenario="normal", status="pass", why="", signed_lock_why="x",
                                   observed={}, phases={}, run="", commit="")
    assert published["priorSource"] == "published-release" and published["certifiedReleasePair"] is False
    assert published["certification"]["role"] == "customer-upgrade-path"
    assert published["certification"]["verdict"] == "advisory"
    assert published["certification"]["advisoryRuling"].endswith("issues/376#issuecomment-6335886760")
    assert published["certification"]["publicReference"] == "ref@sha256:x"
    assert published["certification"]["release"] == {"tag": "honua-2026.1", "url": None, "prerelease": True}
    scaffold = pair.build_receipt({}, scenario="normal", status="pass", why="", signed_lock_why="x",
                                  observed={}, phases={}, run="", commit="")
    assert scaffold["priorSource"] == "trunk-candidate" and scaffold["certification"]["role"] == "trunk-candidate-path"
    assert scaffold["certification"]["verdict"] == "advisory" and scaffold["certification"]["tier"] == "preview"
    assert scaffold["certification"]["advisoryRuling"].endswith("/issues/950")


def _assemble(tmp_path, fragments, expected):
    """Run the gate-upgrade report job's assemble step over the given fragments."""
    import json
    import os
    import shutil
    import subprocess

    import yaml
    if not shutil.which("jq") or not shutil.which("bash"):
        if os.environ.get("CI") == "true":
            raise RuntimeError("jq and bash must be installed on CI")
        pytest.skip("jq/bash unavailable")
    workflow = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/gate-upgrade.yml").read_text())
    step = next(s for s in workflow["jobs"]["report"]["steps"] if s.get("id") == "assemble")
    (tmp_path / "fragments").mkdir(parents=True)
    for index, (gate, status) in enumerate(fragments):
        (tmp_path / "fragments" / f"{index}.json").write_text(json.dumps(
            {"gate": gate, "status": status, "source": "kind", "why": "w", "enforcement": "bootstrap",
             "evidence_url": "u"}))
    env = {**os.environ, "PLATFORM_LABEL": "t", "ENFORCEMENT": "bootstrap", "RUN_URL": "u",
           "ADVISORY_GATES": step["env"]["ADVISORY_GATES"], "ADVISORY_RULING": step["env"]["ADVISORY_RULING"],
           "EXPECTED_COMPOSE_CELLS": str(expected),
           "GITHUB_OUTPUT": str(tmp_path / "out.txt"), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md")}
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, check=True, capture_output=True)
    return json.loads((tmp_path / "out" / "gate-report.json").read_text())


def test_every_kind_fragment_is_preview_evidence_and_compose_cells_are_required(tmp_path):
    """Founder decision D9 (2026-10-26, honua-release#950): Helm on kind is Preview evidence; the GA
    Docker Compose cells decide the runtime half of the upgrade gate."""
    kind_red = [("upgrade-static-compat", "pass"), ("upgrade-compose-normal", "pass"),
                ("upgrade-kind-trunk-candidate-bad-config", "fail"),
                ("upgrade-kind-published-release-normal", "fail"), ("upgrade-kind-smoke-normal", "blocked")]
    report = _assemble(tmp_path / "a", kind_red, 1)
    assert report["overallStatus"] == "pass"
    decided = {g["gate"]: g["decided"] for g in report["gates"]}
    assert decided["upgrade-kind-trunk-candidate-bad-config"] == "advisory-fail"
    assert decided["upgrade-kind-published-release-normal"] == "advisory-fail"
    assert decided["upgrade-kind-smoke-normal"] == "advisory-blocked"
    assert decided["upgrade-compose-normal"] == "pass"
    assert all(g["advisoryRuling"].endswith("issues/950") for g in report["gates"] if g.get("advisory"))
    # A red required compose cell fails the gate, whatever kind says.
    compose_red = [("upgrade-static-compat", "pass"), ("upgrade-compose-normal", "fail"),
                   ("upgrade-kind-trunk-candidate-normal", "pass")]
    assert _assemble(tmp_path / "b", compose_red, 1)["overallStatus"] == "fail"
    # A failed negative control (the gate could not prove it fails) fails the gate too.
    control_red = [("upgrade-static-compat", "pass"), ("upgrade-compose-normal", "pass"),
                   ("upgrade-compose-negative-control", "fail")]
    assert _assemble(tmp_path / "e", control_red, 2)["overallStatus"] == "fail"
    # A required compose cell that never reported fails the gate; kind cells cannot stand in for it.
    missing = [("upgrade-static-compat", "pass"), ("upgrade-kind-trunk-candidate-normal", "pass")]
    assert _assemble(tmp_path / "c", missing, 1)["overallStatus"] == "fail"
    assert _assemble(tmp_path / "d", missing, 0)["overallStatus"] == "pass"
    # A blocked compose cell (no resolvable prior) is blocked, never pass.
    blocked = [("upgrade-static-compat", "pass"), ("upgrade-compose-normal", "blocked")]
    assert _assemble(tmp_path / "f", blocked, 1)["overallStatus"] == "blocked"
