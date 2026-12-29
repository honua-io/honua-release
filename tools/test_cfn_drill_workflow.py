"""The drill workflow: what it renews, what outlives a cancelled run, and how the gates read its proof."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from cfn_drill_stacks import stack_names
import run_cfn_upgrade_dr_drill as cli

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
DRILL_COMMAND = "tools/run_cfn_upgrade_dr_drill.py "
CLOUD_COMMANDS = {"install", "seed", "restore", "restore-steps", "open", "verify-restored", "upgrade", "roll-back", "tear-down",
                  "collect-evidence"}
# These need no AWS call, or a short one on the session the step before them renewed.
SHORT_COMMANDS = {"keep-session", "snapshot", "measurements", "proof"}


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def jobs():
    return load("produce-cfn-upgrade-dr-proof.yml")["jobs"]


def command_of(step):
    text = str(step.get("run", ""))
    return text.split(DRILL_COMMAND, 1)[1].split()[0] if DRILL_COMMAND in text else ""


def uses(step, action):
    return str(step.get("uses", "")).split("@")[0].endswith(f"/{action}")


@pytest.mark.parametrize("job", ["drill", "teardown"])
def test_every_long_cloud_step_starts_with_a_renewed_session_under_its_own_condition(jobs, job):
    renewed = []
    for step in jobs[job]["steps"]:
        if uses(step, "gate-roles"):
            renewed.append(step.get("if"))
        elif uses(step, "gate-operator"):
            renewed.clear()
        elif command_of(step) in CLOUD_COMMANDS:
            assert renewed and renewed.pop() == step.get("if"), step["name"]


def test_the_teardown_runs_after_a_cancelled_or_failed_drill_and_each_part_runs_anyway(jobs):
    teardown = jobs["teardown"]
    assert teardown["if"].startswith("always()") and teardown["needs"] == "drill"
    parts = [step for step in teardown["steps"] if command_of(step) == "tear-down"]
    assert [step["run"].split()[-1] for step in parts] == list(stack_names("1"))
    assert all(step["if"] == "always()" and "continue-on-error" not in step for step in parts)


def test_the_proof_and_receipts_need_a_finished_drill_and_a_clean_teardown(jobs):
    steps = jobs["teardown"]["steps"]
    last_teardown = max(index for index, step in enumerate(steps) if command_of(step) == "tear-down")
    after = [step for step in steps[last_teardown + 1:] if "sync-callbacks" not in str(step.get("run"))]
    assert len(after) == 5
    assert all(step["if"].startswith("needs.drill.result == 'success'") for step in after)


def test_a_failed_drill_keeps_its_evidence_and_no_upload_holds_the_session(jobs):
    steps = jobs["teardown"]["steps"]
    commands = [command_of(step) for step in steps]
    evidence = steps[commands.index("collect-evidence")]
    assert evidence["if"] == "always() && needs.drill.result != 'success'"
    assert commands.index("collect-evidence") < commands.index("tear-down")
    kept = [step for job in jobs.values() for step in job["steps"] if uses(step, "upload-artifact") and "always()" in step["if"]]
    assert [step["with"]["path"].rsplit("/", 1)[-1] for step in kept] == [
        "drill-measurements", "drill-evidence", "drill-evidence"]


def test_every_drill_command_the_workflow_calls_exists(jobs):
    called = {command_of(step) for job in jobs.values() for step in job["steps"]} - {""}
    assert called == set(cli.STEPS)


def test_every_drill_command_is_known_to_need_a_renewed_session_or_not():
    assert CLOUD_COMMANDS.isdisjoint(SHORT_COMMANDS)
    assert CLOUD_COMMANDS | SHORT_COMMANDS == set(cli.STEPS)


def test_an_upgrade_drill_takes_each_template_from_the_installer_commit_its_release_names(jobs):
    steps = {step.get("name"): step for step in jobs["drill"]["steps"]}
    earlier, candidate = steps["Checkout the installer of the earlier release"], steps["Checkout the installer harness"]
    assert earlier["with"]["ref"] == "${{ env.HONUA_DRILL_PRIOR_INSTALLER }}" and earlier["if"] == "inputs.drill == 'upgrade'"
    assert candidate["with"]["ref"].startswith("${{ env.HONUA_DRILL_CANDIDATE_INSTALLER || ")
    assert steps["Install the source stack"]["run"].endswith(
        "install --harness ${{ inputs.drill == 'upgrade' && 'earlier-harness' || 'harness' }}")
    assert earlier["with"]["path"] == "earlier-harness" and candidate["with"]["path"] == "harness"
    assert "upgrade --harness harness --image \"$HONUA_DRILL_CANDIDATE_IMAGE\"" in steps["Upgrade to the candidate while reading"]["run"]


def test_gate_settings_are_read_where_the_environment_resolves_them():
    document = load("produce-cfn-upgrade-dr-proof.yml")
    assert "env" not in document
    assert not any("vars." in str(job.get("env", "")) for job in document["jobs"].values())


@pytest.mark.parametrize(("workflow", "job", "verifier"), [
    ("gate-dr.yml", "cfn-receipt", "booted_restore_proof.py"), ("gate-upgrade.yml", None, "cfn_upgrade_proof.py")])
def test_a_gate_verifies_the_proof_against_the_candidate_manifest(workflow, job, verifier):
    jobs = load(workflow)["jobs"]
    steps = jobs[job]["steps"] if job else [step for item in jobs.values() for step in item.get("steps", [])]
    command, = [str(step["run"]) for step in steps if verifier in str(step.get("run"))]
    assert "--manifest" in command and "nMinusOneDigest" not in command
    if job:
        assert any(uses(step, "candidate-input") for step in steps)
        assert any((step.get("with") or {}).get("name") == "candidate-manifest" for step in steps)
