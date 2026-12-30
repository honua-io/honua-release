"""The operating envelope delegates candidate identity to the release lock."""

from pathlib import Path

ENVELOPE = Path(__file__).resolve().parents[1] / "docs" / "2026.1-operating-envelope.md"
GA_QUALIFICATION = Path(__file__).resolve().parents[1] / "docs" / "GA-UPGRADE-QUALIFICATION.md"
CAPACITY_ENVELOPE = Path(__file__).resolve().parents[1] / "docs" / "CAPACITY-ENVELOPE-2026.1.md"
PLATFORM_MANIFEST = Path(__file__).resolve().parents[1] / "platform-manifest.yaml"
RELEASE_NOTES = Path(__file__).resolve().parents[1] / "release-notes" / "2026.1.md"
RETIRED_N1_DISCLAIMERS = (
    "no rolling-rollback or n-1 reader compatibility",
    "no rolling rollback or n-1 database-reader compatibility",
)

# Retired September draft identities. They must not remain as current pins.
RETIRED = (
    "0.1.9-beta.0",
    "`1.6.0`",
    "`0.1.11`",
    "candidate is not yet cut",
    "Whole BuiltInProcessCatalog GA",
)


def test_envelope_uses_release_identity_without_a_copied_pin_table():
    text = ENVELOPE.read_text(encoding="utf-8")
    assert "[release notes](../release-notes/2026.1.md)" in text
    assert "signed release lock" in text
    assert "[release lock draft](platform-lock.v1.draft.yaml)" in text
    assert "[incomplete and unqualified](SDK-SERVER-COMPATIBILITY.md)" in text
    assert "Resolve component versions from the candidate lock" in text
    assert "a published package" in text
    assert "alone does not establish a qualified pairing" in text
    assert "Honua Studio" in text
    preview = text.split("## 2026.1 tiers", 1)[1].split("## Multi-tenancy", 1)[0]
    assert "GP catalog" in preview and "Preview" in preview
    assert "single-tenant only" in text
    for retired in RETIRED:
        assert retired not in text, retired


def test_envelope_states_two_step_migration_rule_without_retired_n1_disclaimer():
    from upgrade_release_notes import UPGRADE_POLICY

    envelope_text = ENVELOPE.read_text(encoding="utf-8")
    ga_text = GA_QUALIFICATION.read_text(encoding="utf-8")
    sources = {
        "docs/2026.1-operating-envelope.md": envelope_text,
        "docs/GA-UPGRADE-QUALIFICATION.md": ga_text,
        "tools/upgrade_release_notes.py": UPGRADE_POLICY,
    }
    for name, text in sources.items():
        lowered = " ".join(text.split()).lower()
        for phrase in RETIRED_N1_DISCLAIMERS:
            assert phrase not in lowered, f"{name}: {phrase}"
        assert "two-step migration rule" in lowered, name
        assert "previous-image-on-new-schema" in text, name
        assert "n-1 reader" in lowered, name
        assert "reader-incompatible" in lowered, name
        assert "below schema 135" in lowered, name
    intro = " ".join(envelope_text.split("## 2026.1 deployment certification scope", 1)[0].split()).lower()
    assert "must be idempotent and tested on an installed stack" in intro
    assert "below schema 135" in intro
    normalized = " ".join(envelope_text.split())
    assert "additive migration" in normalized.lower()
    assert "UPGRADE-RUNBOOK.md#5-roll-back-the-boundary" in normalized
    row = next(line for line in envelope_text.splitlines()
               if line.startswith("| Schema migration and recovery |"))
    assert "reader-incompatible" in row.lower()
    assert "below schema 135" in row.lower()
    assert "UPGRADE-RUNBOOK.md#5-roll-back-the-boundary" in row


def test_release_notes_states_six_ga_dimensions_and_eight_slo_signals():
    normalized = " ".join(RELEASE_NOTES.read_text(encoding="utf-8").split())
    lowered = normalized.lower()
    assert "eight ga dimensions" not in lowered
    assert "six ga dimensions and eight required slo signals" in lowered
    assert "`gpWorkers` and `gpQueueDepth`" in normalized
    assert "preview evidence" in lowered


def test_capacity_and_recovery_contracts_mark_aws_ecs_unmeasured():
    manifest_text = PLATFORM_MANIFEST.read_text(encoding="utf-8")
    dr_lines = manifest_text.split("disasterRecovery:", 1)[0].splitlines()[-8:]
    dr_comments = " ".join(line.lstrip("# ") for line in dr_lines)
    capacity_text = CAPACITY_ENVELOPE.read_text(encoding="utf-8")
    notes_text = RELEASE_NOTES.read_text(encoding="utf-8")
    sections = {
        "CAPACITY-ENVELOPE-2026.1.md": capacity_text.split("## Substrate", 1)[1].split("## ", 1)[0],
        "2026.1.md": notes_text.split("Capacity: ", 1)[1].split("\n\n", 1)[0],
        "platform-manifest.yaml": dr_comments,
    }
    for name, section in sections.items():
        lowered = " ".join(section.split()).lower()
        assert "aws ecs fargate" in lowered, name
        assert "unmeasured" in lowered, name
        assert "unqualified in 2026.1" in lowered, name
    assert "topology: local-docker-single-tenant" in manifest_text
