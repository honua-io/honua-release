import json
from pathlib import Path
import re
import subprocess

import pytest

import check_public_content

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE_NOTES = REPO_ROOT / "release-notes/2026.1.md"
CAPABILITY_MATRIX = REPO_ROOT / "certification/sources/server/capability-matrix.v1.json"
GA_LEDGER = REPO_ROOT / "certification/ga-capabilities.v1.json"
# Maps matrix keys to (Release tiers Preview label, What ships label).
RELEASE_NOTE_PROTOCOLS = (
    ("serve.sensorthings", "OGC SensorThings 1.1", "SensorThings"),
    ("serve.ogc-api-coverages", "OGC API Coverages", "Coverages"),
    ("serve.wmts", "WMTS 1.0", "WMTS 1.0"),
    ("serve.wps", "WPS 2.0", "WPS 2.0"),
)


def repository(root, paths):
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    policy = root / ".github/hygiene.json"
    policy.parent.mkdir()
    source = Path(__file__).resolve().parents[1] / ".github/hygiene.json"
    policy.write_text(source.read_text())
    for relative in paths:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)


@pytest.mark.parametrize("path", [
    "tools/vendor-terms/reports/new-report.md",
    "docs/2026.1-lambda-ga-bill.md",
    "docs/rehearsals/2026-09-12-licensing-disabled.md",
])
def test_rejects_reintroduced_internal_content(tmp_path, path, capsys):
    repository(tmp_path, [path])
    assert check_public_content.main(tmp_path) == 1
    assert path in capsys.readouterr().out


def test_preserves_release_contracts_workflows_and_synthetic_fixtures(tmp_path):
    repository(tmp_path, ["contracts/promise.json", "release-notes/2026.1.md",
                          ".github/workflows/publish.yml", "tools/fixtures/synthetic.json"])
    assert check_public_content.main(tmp_path) == 0


@pytest.mark.parametrize("policy", [{}, {"denied_public_paths": []},
                                     {"denied_public_paths": [""]}])
def test_missing_or_malformed_policy_fails_closed(tmp_path, policy):
    repository(tmp_path, [])
    (tmp_path / ".github/hygiene.json").write_text(json.dumps(policy))
    assert check_public_content.main(tmp_path) == 1


def matrix_tiers():
    matrix = json.loads(CAPABILITY_MATRIX.read_text(encoding="utf-8"))
    non_ga = set(json.loads(GA_LEDGER.read_text(encoding="utf-8"))["nonGaStatuses"])
    tiers = {}
    for entry in matrix["capabilities"]:
        status = entry.get("status")
        if status in non_ga:
            tiers[entry["key"]] = status
        elif (entry.get("maturity") or {}).get("implemented", 0) > 0:
            tiers[entry["key"]] = "ga"
    return tiers


def table_row(text, heading, label):
    section = text.split(heading, 1)[1].split("\n## ", 1)[0]
    prefix = f"| {label} |"
    for line in section.splitlines():
        if line.startswith(prefix):
            return line
    raise AssertionError(f"missing row {label!r} under {heading!r}")


def unlabelled_ships_mentions(ships_text, label):
    pattern = re.compile(rf"\b{re.escape(label)}\b(?! \(Preview\))")
    return bool(pattern.search(ships_text))


def check_protocol_tier(item, tiers, rows):
    key, preview_label, ships_label = item
    tier = tiers[key]
    preview_row, experimental_row, ships_text = rows
    if tier == "preview":
        issues = []
        if preview_label not in preview_row:
            issues.append(f"{key} missing from Preview row")
        if unlabelled_ships_mentions(ships_text, ships_label):
            issues.append(f"{key} lacks (Preview) mark in What ships")
        return issues
    if tier == "ga":
        issues = []
        if preview_label in preview_row or preview_label in experimental_row:
            issues.append(f"{key} listed as non-GA in Release tiers")
        if f"{ships_label} (Preview)" in ships_text:
            issues.append(f"{key} marked (Preview) in What ships")
        return issues
    return [f"unexpected tier {tier!r} for {key}"]


def release_notes_tier_mismatches(notes_text, tiers):
    ga_row = table_row(notes_text, "## Release tiers", "**GA**")
    preview_row = table_row(notes_text, "## Release tiers", "**Preview**")
    experimental_row = table_row(notes_text, "## Release tiers", "**Experimental**")
    ogc_row = table_row(notes_text, "## What ships", "OGC APIs and classic OGC")
    cloud_row = table_row(notes_text, "## What ships", "Cloud-native data")
    ships_text = f"{ogc_row.split('|')[2]} {cloud_row.split('|')[2]}"
    rows = (preview_row, experimental_row, ships_text)
    mismatches = [
        issue for item in RELEASE_NOTE_PROTOCOLS for issue in check_protocol_tier(item, tiers, rows)
    ]
    if "certification/ga-capabilities.v1.json" not in ga_row:
        mismatches.append("GA definition must cite certification/ga-capabilities.v1.json")
    if "except those marked Preview or Experimental" not in ga_row:
        mismatches.append("GA scope must exclude Preview and Experimental items")
    branch_label = "GeoServices VersionManagementServer (branch versioning)"
    if tiers["editing.branch-versioning"] == "experimental" and branch_label in preview_row:
        mismatches.append("branch versioning must be Experimental, not Preview")
    return mismatches


def test_release_notes_tiers_match_capability_matrix():
    notes_text = RELEASE_NOTES.read_text(encoding="utf-8")
    assert release_notes_tier_mismatches(notes_text, matrix_tiers()) == []


@pytest.mark.parametrize(("old", "new"), [
    ("Coverages (Preview)", "Coverages"),
    ("WMTS 1.0 (Preview)", "WMTS 1.0"),
    ("WPS 2.0 (Preview)", "WPS 2.0"),
    ("OGC API Coverages, ", ""),
    ("certification/ga-capabilities.v1.json", "the release gates"),
])
def test_release_notes_tier_check_rejects_drift(old, new):
    notes_text = RELEASE_NOTES.read_text(encoding="utf-8")
    assert old in notes_text
    assert release_notes_tier_mismatches(notes_text.replace(old, new, 1), matrix_tiers())


def test_release_notes_tier_check_rejects_ga_sensorthings_mismatch():
    notes_text = RELEASE_NOTES.read_text(encoding="utf-8")
    tiers = matrix_tiers()
    tiers["serve.sensorthings"] = "ga"
    assert any("serve.sensorthings" in issue for issue in release_notes_tier_mismatches(notes_text, tiers))
