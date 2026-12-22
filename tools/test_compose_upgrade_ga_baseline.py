"""GA admission cannot substitute newer RCs or nightly images for the shipped rc.2 baseline."""
import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

import compose_upgrade_prior as cu
from test_compose_upgrade_prior import REPO, candidate_manifest, rc

ROOT = Path(__file__).resolve().parents[1]


def resolve_ga(releases, label="2026.1.0"):
    manifest = candidate_manifest()
    manifest["platformRelease"] = label

    def forbidden_fallback(*args):
        pytest.fail("GA must never consult nightly fallback sources")

    return cu.resolve(manifest, yaml.safe_dump(manifest).encode(), releases=releases,
                      nightly_locks=forbidden_fallback, certified_nightlies=forbidden_fallback)


@pytest.mark.parametrize("tag", ["2026.1-rc.2", "honua-2026.1-rc.2", "2026.1.0-rc.2", "honua-2026.1.0-rc.2"])
@pytest.mark.parametrize("label", ["2026.1", "honua-2026.1", "2026.1.0"])
def test_ga_selects_rc2_even_when_a_newer_rc_exists(tag, label):
    pair = resolve_ga([rc("2026.1-rc.3", "2026-12-01T00:00:00Z", "3"),
                       rc(tag, "2026-11-20T00:00:00Z", "2")], label)
    assert pair["prior"] == f"{REPO}@sha256:" + "2" * 64
    assert pair["prior_selected_from"] == tag
    assert pair["prior_source"] == cu.PUBLISHED_RC
    assert pair["prior_release_url"] == f"https://r/{tag}"


@pytest.mark.parametrize("releases", [
    [],
    [rc("2026.1-rc.1", "2026-11-01T00:00:00Z", "1")],
    [rc("2026.1-rc.3", "2026-12-01T00:00:00Z", "3")],
    [rc("2026.1-rc.2", "2026-11-20T00:00:00Z", "2", draft=True)],
    [rc("2026.1-rc.2", None, "2")],
    [rc("2026.1-rc.2", "2026-11-20T00:00:00Z", "2"),
     rc("honua-2026.1.0-rc.2", "2026-11-21T00:00:00Z", "3")],
])
def test_ga_refuses_missing_unpublished_or_ambiguous_baseline_without_fallback(releases):
    with pytest.raises(cu.PairError, match="exactly one published.*rc.2 baseline"):
        resolve_ga(releases)


@pytest.mark.parametrize("digest", ["c", "d", "e"])
def test_ga_refuses_candidate_identical_baseline_without_fallback(digest):
    with pytest.raises(cu.PairError, match="baseline is the candidate image"):
        resolve_ga([rc("2026.1-rc.2", "2026-11-20T00:00:00Z", digest)])


def test_ga_refuses_baseline_without_immutable_server_image():
    with pytest.raises(cu.PairError, match="exactly one honua-server image digest"):
        resolve_ga([rc("2026.1-rc.2", "2026-11-20T00:00:00Z", "2", body="no image")])


def test_malformed_candidate_version_cannot_enable_rc_fallback():
    with pytest.raises(ValueError):
        resolve_ga([rc("2026.1-rc.3", "2026-12-01T00:00:00Z", "3")], "2026.1.garbage")


PROMOTABLE_LABELS = ["2026.1-rc.3", "2026.1-rc.4", "honua-2026.1-rc.4", "2026.1.0-rc.4"]
RC2_AND_RC3 = [rc("2026.1-rc.2", "2026-11-20T00:00:00Z", "2"), rc("2026.1-rc.3", "2026-12-01T00:00:00Z", "3")]


@pytest.mark.parametrize("label", PROMOTABLE_LABELS)
def test_a_candidate_promotable_to_ga_upgrades_from_rc2_and_carries_the_ga_version(label):
    pair = resolve_ga(RC2_AND_RC3, label)
    assert pair["prior_selected_from"] == "2026.1-rc.2"
    assert pair["candidate_version"] == "2026.1.0"


@pytest.mark.parametrize("label", PROMOTABLE_LABELS)
def test_a_promotable_candidate_without_preservation_evidence_names_every_unproven_check(label):
    pair = resolve_ga(RC2_AND_RC3, label)
    result = cu.build_receipt(pair, scenario="normal", status="pass", why="rows survived", observed={},
                              phases={}, harness={}, run="run", commit="commit")
    assert result["status"] == "fail"
    assert result["unprovenChecks"] == [
        "candidate version", "credential preservation", "saved map preservation",
        "published service preservation", "vocabulary metadata preservation", "forward upgrade"]
    for check in result["unprovenChecks"]:
        assert f"{check} refused:" in result["why"]


def test_a_promotable_candidate_that_loses_credentials_fails():
    from test_compose_upgrade_version import evidence, receipt
    pair, phases = evidence("2026.1-rc.4")
    proven = receipt(pair, phases)
    assert proven["status"] == "pass" and proven["unprovenChecks"] == []
    lost = {**proven["observed"], "credentials": {"schema": 1, "status": "fail"}}
    result = receipt(pair, phases, observed=lost)
    assert result["status"] == "fail" and result["unprovenChecks"] == ["credential preservation"]


@pytest.mark.parametrize("status", ["blocked", "fail"])
def test_an_upgrade_that_never_ran_still_names_the_checks_it_did_not_prove(status):
    result = cu.build_receipt({"ready": "0"}, scenario="normal", status=status, why="no baseline", observed={},
                              phases={}, harness={}, run="run", commit="commit")
    assert result["status"] == status
    assert result["why"].startswith("no baseline")
    assert all(check in result["why"] for check in result["unprovenChecks"])
    assert len(result["unprovenChecks"]) == 6


@pytest.mark.parametrize("unread", ["not-applicable", "skipped", "missing", None])
def test_only_an_explicit_pass_proves_a_required_check(unread):
    evidence = {"saved map preservation": {"status": unread}}
    assert cu.preservation_verdict("pass", "rows survived", evidence)[0] == "fail"


@pytest.mark.parametrize("label", [None, "", "dev-local", "2026.1.garbage"])
def test_an_unreadable_candidate_label_refuses_instead_of_waiving_the_checks(label):
    with pytest.raises(ValueError, match="not a platform label"):
        resolve_ga(RC2_AND_RC3, label)


def test_another_release_line_keeps_the_latest_published_rc_and_still_requires_the_checks():
    pair = resolve_ga(RC2_AND_RC3, "2027.1-rc.1")
    assert pair["prior_selected_from"] == "2026.1-rc.3"
    assert pair["candidate_version"] == "2027.1.0"


@pytest.mark.parametrize("label", ["2026.1.1-rc.1", "2026.2-rc.1"])
def test_a_candidate_after_ga_cannot_take_an_rc_as_its_baseline(label):
    ga = {"tag_name": "honua-2026.1.0", "draft": False, "prerelease": False, "published_at": "2027-01-20T00:00:00Z",
          "assets": [{"name": "platform-lock.json"}, {"name": "platform-lock.sigstore.json"}]}
    with pytest.raises(cu.PairError, match="honua-2026.1.0 is published"):
        resolve_ga([*RC2_AND_RC3, ga], label)


@pytest.mark.parametrize("probe", ["credentials", "maps", "services", "vocabulary"])
def test_the_harness_has_no_switch_that_skips_a_preservation_probe(tmp_path, probe):
    """A probe that cannot reach its server must fail its harness step, whatever the environment says."""
    harness = (ROOT / "e2e/harness/upgrade-chaos.sh").read_text().split("\ntrap cleanup EXIT\n", 1)[0]
    (tmp_path / "bin").mkdir()
    python = tmp_path / "bin/python3"
    python.write_text('#!/bin/sh\necho "$*" >> "$E2E_OUT/probes"\nexit 1\n')
    python.chmod(0o755)
    disabled = {f"COMPOSE_UPGRADE_{name}_PROOF": "false" for name in ("CREDENTIAL", "MAP", "SERVICE", "VOCABULARY")}
    result = subprocess.run(
        ["bash", "-c", "source /dev/stdin"], text=True, capture_output=True, cwd=ROOT,
        input=f"{harness}\ndb_exec() {{ echo '{{}}'; }}\ncu_{probe} seed && echo SKIPPED\n",
        env={**os.environ, **disabled, "E2E_OUT": str(tmp_path), "TMPDIR": str(tmp_path),
             "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"})
    assert "SKIPPED" not in result.stdout, result.stderr
    assert f"compose_upgrade_{probe}.py" in (tmp_path / "probes").read_text()


def test_an_unreadable_migration_journal_is_not_an_empty_one(tmp_path):
    harness = (ROOT / "e2e/harness/upgrade-chaos.sh").read_text().split("\ntrap cleanup EXIT\n", 1)[0]
    result = subprocess.run(
        ["bash", "-c", "source /dev/stdin"], text=True, capture_output=True, cwd=ROOT,
        input=f"""{harness}
db_exec() {{ [[ "$1" != *schema_versions* ]]; }}
capture_state "$OUT/journal" "$OUT/checksums" && echo CAPTURED || echo REFUSED
""",
        env={**os.environ, "E2E_OUT": str(tmp_path)})
    assert result.stdout.splitlines() == ["REFUSED"], result.stderr


def test_cli_reports_missing_ga_baseline_as_unavailable(tmp_path, capsys):
    manifest = candidate_manifest()
    manifest["platformRelease"] = "2026.1.0"
    candidate_path = tmp_path / "candidate.yaml"
    candidate_path.write_text(yaml.safe_dump(manifest))
    releases_path = tmp_path / "releases.json"
    releases_path.write_text(json.dumps([[rc("2026.1-rc.3", "2026-12-01T00:00:00Z", "3")]]))
    assert cu.main(["resolve", "--candidate-manifest", str(candidate_path),
                    "--releases-json", str(releases_path)]) == 0
    output = capsys.readouterr().out
    assert output.startswith("ready=0\nwhy=compose prior unavailable:")
    assert "rc.2 baseline" in output
    assert "\nprior=" not in output
