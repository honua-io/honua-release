"""Contract tests for the live-failure-suite GitHub Actions workflow."""

from __future__ import annotations

from pathlib import Path
import re
import yaml

from tools.live_failure_suite import StackVariant, resolve_cases
from tools.live_failure_suite.injectors import validate_case_variant

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "live-failure-suite.yml"


def _load_workflow() -> tuple[str, dict]:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    return text, yaml.safe_load(text)


def test_workflow_has_dispatch_and_no_schedule():
    text, doc = _load_workflow()
    triggers = doc.get("on", doc.get(True))
    assert "workflow_dispatch" in triggers
    assert "schedule" not in triggers
    assert not re.search(r"^\s*#\s*schedule:\s*$", text, re.M)
    assert not re.search(r"^\s*#\s*-\s*cron:", text, re.M)


def test_workflow_fails_closed_without_masking_patterns():
    text, doc = _load_workflow()
    assert "|| true" not in text
    assert "not red" not in text
    assert "continue-on-error" not in text
    assert '[ "$OVERALL" = "pass" ]' in text
    job = doc["jobs"]["live-failure-suite"]
    assert job["environment"] == "gate"
    assert doc["permissions"]["id-token"] == "write"
    upload = next(step for step in job["steps"] if "upload-artifact" in str(step.get("uses", "")))
    assert upload["with"]["if-no-files-found"] == "error"


def test_workflow_checks_ephemeral_inputs_and_rolling_bake_window():
    text, doc = _load_workflow()
    triggers = doc.get("on", doc.get(True))
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["stack_variant"]["options"] == ["standard", "high-availability"]
    default_plan = resolve_cases(inputs["case_set"]["default"])
    for spec in default_plan:
        validate_case_variant(spec, StackVariant(inputs["stack_variant"]["default"]))
    assert "bake_probe" in inputs["case_set"]["options"]
    assert inputs["bake_window_minutes"]["default"] == "10"
    assert "150 USD/mo" in inputs["stack_name"]["description"]
    assert "good_image_uri" in inputs
    assert "bad_image_uri" in inputs
    assert "^honua-gate-[1-9][0-9]*$" in text
    assert "--stack-variant" in text
    assert "--bake-window-minutes" in text
    assert "--good-image-uri" in text
    assert "--bad-image-uri" in text


def test_workflow_checks_zero_executed_skipped_and_missing_assertions():
    text, _ = _load_workflow()
    for token in (
        "planned > 0",
        "executed == planned",
        'counts.get("skipped", 1) == 0',
        'counts.get("missing_assertion", 1) == 0',
        'counts.get("unexpected_fail", 1) == 0',
        'counts.get("unexpected_pass", 1) == 0',
    ):
        assert token in text
