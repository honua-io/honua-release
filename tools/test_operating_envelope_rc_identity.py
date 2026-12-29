"""The operating envelope delegates candidate identity to the release lock."""

from pathlib import Path

ENVELOPE = Path(__file__).resolve().parents[1] / "docs" / "2026.1-operating-envelope.md"
RELEASE_NOTES = Path(__file__).resolve().parents[1] / "release-notes" / "2026.1.md"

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
    normalized = " ".join(ENVELOPE.read_text(encoding="utf-8").split())
    lowered = normalized.lower()
    assert "no rolling-rollback or n-1 reader compatibility" not in lowered
    assert "two-step migration rule" in lowered
    assert "previous-image-on-new-schema" in normalized
    assert "additive migration" in lowered or "additive migrations" in lowered
    assert "n-1 reader" in lowered


def test_release_notes_states_six_ga_dimensions_and_eight_slo_signals():
    normalized = " ".join(RELEASE_NOTES.read_text(encoding="utf-8").split())
    lowered = normalized.lower()
    assert "eight ga dimensions" not in lowered
    assert "six ga dimensions and eight required slo signals" in lowered
    assert "`gpWorkers` and `gpQueueDepth`" in normalized
    assert "preview evidence" in lowered
