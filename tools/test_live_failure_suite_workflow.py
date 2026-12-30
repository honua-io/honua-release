"""Contract tests for the live-failure-suite GitHub Actions workflow."""

from __future__ import annotations

from pathlib import Path
import re
import yaml

from tools.live_failure_suite.cli import SIGN_IN_ANSWERS
from tools.live_failure_suite import StackVariant, resolve_cases
from tools.live_failure_suite.cases import CASE_SETS
from tools.live_failure_suite.injectors import validate_case_variant
from tools.live_failure_suite.issue_states import ACCESS
from tools.live_failure_suite.soak.candidate_runs import INSTALL_STEP, RUN_TITLE_RE, VERDICT_STEPS
from tools.live_failure_suite.soak.command import LONGEST_SOAK_MINUTES, SHORTEST_SOAK_MINUTES
from tools.live_failure_suite.soak.steady_load import IMPORTS_END_LIMIT_SECONDS
from tools.live_failure_suite.suite_runner import CLEAN_UP_RESERVE_SECONDS, INBOX_SETTLE_SECONDS, PROCEDURES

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


def test_workflow_checks_ephemeral_inputs():
    text, doc = _load_workflow()
    triggers = doc.get("on", doc.get(True))
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["stack_variant"]["options"] == ["standard", "high-availability"]
    default_plan = resolve_cases(inputs["case_set"]["default"])
    for spec in default_plan:
        validate_case_variant(spec, StackVariant(inputs["stack_variant"]["default"]))
    for name in ("core", "failure", "bake_probe", "upgrade"):
        for spec in resolve_cases(name):
            validate_case_variant(spec, StackVariant.HIGH_AVAILABILITY)
    for spec in resolve_cases("load"):
        validate_case_variant(spec, StackVariant.STANDARD)
    assert "bake_probe" in inputs["case_set"]["options"]
    assert "bake_window_minutes" not in inputs
    assert "good_image_uri" in inputs
    assert "bad_image_uri" in inputs
    assert "--stack-variant" in text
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
        'counts.get("inconclusive", 1) == 0',
        'counts.get("rig_fault", 1) == 0',
    ):
        assert token in text


def test_a_run_creates_its_own_install_and_always_deletes_it():
    _, doc = _load_workflow()
    assert "stack_name" not in doc.get("on", doc.get(True))["workflow_dispatch"]["inputs"]
    steps = doc["jobs"]["live-failure-suite"]["steps"]
    commands = [str(step.get("run", "")) for step in steps]

    def position(command: str) -> int:
        [index] = [index for index, text in enumerate(commands) if command in text]
        return index

    order = [position(command) for command in (
        "cli.py plan", "cli.py read-issue-states", "create-install", "create-experiments", "cli.py run",
        "collect-evidence", "tear-down")]
    assert order == sorted(order) and order[0] == order[1]
    teardown = steps[order[-1]]
    assert teardown["if"] == "always() && steps.install.outcome != 'skipped'"
    for command, step in ((order[-2], steps[order[-2] - 1]), (order[-1], steps[order[-1] - 1])):
        assert step["uses"].endswith("/gate-roles") and step["if"] == steps[command]["if"]
    evidence = steps[order[-2]]
    assert evidence["if"] == "failure() && steps.install.outcome != 'skipped'" and evidence["timeout-minutes"] <= 5
    assert steps[order[2]]["id"] == "install"


def test_the_plan_knows_the_repository_and_the_token_of_every_owner_of_issues():
    _, doc = _load_workflow()
    [plan] = [step for step in doc["jobs"]["live-failure-suite"]["steps"] if step.get("id") == "plan"]
    assert {variable for variables in ACCESS.values() for variable in variables} <= set(plan["env"])


def test_evidence_and_sign_in_answers_land_in_the_uploaded_report():
    text, doc = _load_workflow()
    steps = doc["jobs"]["live-failure-suite"]["steps"]
    [upload] = [step["with"] for step in steps if "upload-artifact" in str(step.get("uses", ""))]
    [mint] = [step["with"] for step in steps if "gate-operator" in str(step.get("uses", ""))]
    assert mint["answers_file"] == f"{upload['path']}/{SIGN_IN_ANSWERS}"
    assert '--evidence-dir "$RUNNER_TEMP/live-failure-suite/install"' in text


def test_the_suite_updates_its_install_with_the_checked_out_installers_script():
    text, _ = _load_workflow()
    assert '--harness harness --install-journal "$RUNNER_TEMP/gate-stack/stacks.json"' in text
    assert "grep -q -- --disposable-gate-stack harness/aws/scripts/create-launch-stack-change-set.sh" in text


def test_the_suite_ends_before_the_fault_role_and_the_job_do():
    _, doc = _load_workflow()
    inputs = doc.get("on", doc.get(True))["workflow_dispatch"]["inputs"]
    dispatchable_sets = [name for name in inputs["case_set"]["options"] if name not in ("custom", "soak", "soak-verdict")]
    job = doc["jobs"]["live-failure-suite"]
    [run] = [step["run"] for step in job["steps"] if "cli.py run" in str(step.get("run", ""))]
    [fault_role] = [step["with"] for step in job["steps"] if "role-duration-seconds" in step.get("with", {})]
    minutes = int(re.search(r"--max-minutes (\d+)", run)[1])
    assert minutes * 60 < fault_role["role-duration-seconds"]
    time_for_cases = minutes * 60 - CLEAN_UP_RESERVE_SECONDS - INBOX_SETTLE_SECONDS
    core = [PROCEDURES[case_id] for case_id in CASE_SETS["core"]]
    assert sum(max(case.minimum_seconds, case.retry_seconds) for case in core) <= time_for_cases
    for name in dispatchable_sets:
        assert sum(PROCEDURES[case_id].minimum_seconds for case_id in CASE_SETS[name]) <= time_for_cases, name
    assert set().union(*(CASE_SETS[name] for name in dispatchable_sets)) == set(CASE_SETS["all"])
    install_and_teardown_minutes = 140
    assert minutes + install_and_teardown_minutes < job["timeout-minutes"]


def test_the_validators_the_publisher_requires_are_installed_before_any_role_is_assumed():
    _, doc = _load_workflow()
    steps = doc["jobs"]["live-failure-suite"]["steps"]
    names = [step.get("name", "") for step in steps]
    installed = names.index("Install the template validators the harness pins")
    assert names.index("Require a harness commit from its trunk") < installed
    assert installed < names.index("Assume the gate lane role for the install")
    script = steps[installed]["run"]
    assert "-r harness/aws/cloudformation/container-product/requirements-dev.txt" in script
    assert 'harness/aws/scripts/install-cfn-guard.py "$RUNNER_TEMP/cfn-bin/cfn-guard"' in script
    assert 'echo "$RUNNER_TEMP/cfn-bin" >> "$GITHUB_PATH"' in script


def test_a_soak_ends_before_the_fault_role_does_and_its_choices_are_in_range():
    _, doc = _load_workflow()
    job = doc["jobs"]["live-failure-suite"]
    [soak] = [step for step in job["steps"] if "soak/command.py run" in str(step.get("run", ""))]
    [suite] = [step for step in job["steps"] if "/cli.py run" in str(step.get("run", ""))]
    assert (soak["if"], suite["if"]) == ("inputs.case_set == 'soak'", "inputs.case_set != 'soak'")
    minutes = int(re.search(r"--max-minutes (\d+)", soak["run"])[1])
    reserved = CLEAN_UP_RESERVE_SECONDS + INBOX_SETTLE_SECONDS + IMPORTS_END_LIMIT_SECONDS
    assert LONGEST_SOAK_MINUTES * 60 + reserved <= minutes * 60
    default = int(doc.get("on", doc.get(True))["workflow_dispatch"]["inputs"]["soak_minutes"]["default"])
    assert SHORTEST_SOAK_MINUTES <= default <= LONGEST_SOAK_MINUTES


def test_a_soak_can_be_found_by_its_image_and_carries_its_deletion():
    _, doc = _load_workflow()
    title = doc["run-name"]
    form = "Soak {0}, part {1} of {2}"
    assert f"format('{form}', inputs.soak_campaign, inputs.soak_part, inputs.server_image)" in title
    image = "registry.example.invalid/honua@sha256:" + "a" * 64
    found = RUN_TITLE_RE.fullmatch(form.format("rc3-first", 2, image))
    assert (found["campaign"], found["part"], found["image"]) == ("rc3-first", "2", image)
    assert "format('Soak verdict on {0}'" in title and not RUN_TITLE_RE.fullmatch(f"Soak verdict on {image}")
    names = [step.get("name") for step in doc["jobs"]["live-failure-suite"]["steps"]]
    assert {*VERDICT_STEPS, INSTALL_STEP} <= set(names)
    added = names.index("Add the deletion to the soak's summary")
    deleted = names.index("Delete the install and prove nothing billable is left")
    assert deleted < added < names.index("Upload live failure suite report")


def test_a_verdict_only_reads_and_never_displaces_a_waiting_soak():
    _, doc = _load_workflow()
    verdict, suite = doc["jobs"]["soak-verdict"], doc["jobs"]["live-failure-suite"]
    assert verdict["permissions"] == {"actions": "read", "contents": "read"} and "environment" not in verdict
    for job in (verdict, suite):
        assert "github.ref == 'refs/heads/trunk'" in job["if"]
    assert "inputs.case_set == 'soak-verdict'" in verdict["if"] and "inputs.case_set != 'soak-verdict'" in suite["if"]
    assert "inputs.case_set == 'soak-verdict' && 'soak-verdict'" in doc["concurrency"]["group"]
    [judge] = [step for step in verdict["steps"] if "soak/command.py combine" in str(step.get("run", ""))]
    assert "pipefail" in judge["run"] and "${{" not in judge["run"]
