"""Contract tests for the live-failure-suite GitHub Actions workflow."""

from __future__ import annotations

import json
from pathlib import Path
import re

import pytest
import yaml

from tools.gate_reservation import SUITE_SIDE_BY_SIDE
from tools.gate_stack_session import CALLBACK_SYNC_VARIABLE
from tools.live_failure_suite.cli import CALLBACK_SYNC, SIGN_IN_ANSWERS
from tools.live_failure_suite import StackVariant, resolve_cases
from tools.live_failure_suite.cases import CASE_SETS
from tools.live_failure_suite.injectors import validate_case_variant
from tools.live_failure_suite.issue_states import ACCESS
from tools.live_failure_suite.soak import command
from tools.live_failure_suite.soak.candidate_runs import (
    CHECK_STEP, DRY_RUN_TITLE, EXPERIMENTS_STEP, INSTALL_STEP, PART_JOB_RE, SOAK_TITLE, VERDICT_STEPS, ServerImage, install_id)
from tools.live_failure_suite.soak.command import LONGEST_SOAK_MINUTES, SHORTEST_SOAK_MINUTES
from tools.live_failure_suite.soak.steady_load import IMPORTS_END_LIMIT_SECONDS
from tools.live_failure_suite.suite_runner import CLEAN_UP_RESERVE_SECONDS, INBOX_SETTLE_SECONDS, PROCEDURES

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "live-failure-suite.yml"


BAD_IMAGE = "registry.example/honua@sha256:" + "b" * 64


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
    [upload] = [
        step for step in job["steps"]
        if "upload-artifact" in str(step.get("uses", ""))
        and str((step.get("with") or {}).get("name", "")).startswith("live-failure-suite-")
    ]
    assert upload["with"]["if-no-files-found"] == "error"


def test_workflow_checks_ephemeral_inputs():
    text, doc = _load_workflow()
    triggers = doc.get("on", doc.get(True))
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["stack_variant"]["options"] == [variant.value for variant in StackVariant]
    default_plan = resolve_cases(inputs["case_set"]["default"])
    for spec in default_plan:
        validate_case_variant(spec, StackVariant(inputs["stack_variant"]["default"]))
    for name in ("core", "failure", "bake_probe", "upgrade"):
        for spec in resolve_cases(name):
            validate_case_variant(spec, StackVariant.HIGH_AVAILABILITY)
    for spec in resolve_cases("hard-kill"):
        validate_case_variant(spec, StackVariant.HARD_KILL)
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
    [upload] = [
        step["with"] for step in steps
        if "upload-artifact" in str(step.get("uses", ""))
        and str((step.get("with") or {}).get("name", "")).startswith("live-failure-suite-")
    ]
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
    assert set().union(*(CASE_SETS[name] for name in dispatchable_sets)) == set(CASE_SETS["all"]) | set(CASE_SETS["hard-kill"])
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


def test_a_soak_is_found_by_the_digest_in_the_name_of_its_jobs_and_by_nothing_that_names_a_registry():
    text, doc = _load_workflow()
    job = doc["jobs"]["live-failure-suite"]
    form = "soak part {0} of {1}, {2}, source {3}"
    assert (f"format('{form}', matrix.entry.part, needs.matrix.outputs.parts, "
            "needs.matrix.outputs.digest, needs.matrix.outputs.source)") in " ".join(job["name"].split())
    digest = "sha256:" + "a" * 64
    found = PART_JOB_RE.fullmatch(form.format(2, 5, digest, "1" * 40))
    assert (found["part"], found["parts"], found["digest"], found["source"]) == ("2", "5", digest, "1" * 40)
    title = doc["run-name"]
    assert f"format('{SOAK_TITLE}{{0}}{{1}}', inputs.stack_variant, inputs.soak_dry_run && '{DRY_RUN_TITLE}' || '')" in title
    assert not "Soak verdict on run".startswith(SOAK_TITLE) and "image" not in title
    assert not re.search(r"\$\{\{[^}]*(server_image|good_image_uri|bad_image_uri)", text)


def test_every_job_masks_the_registry_before_anything_can_print_it():
    _, doc = _load_workflow()
    for job in doc["jobs"].values():
        commands = [str(step.get("run", "")) for step in job["steps"]]
        masked = commands.index("python3 tools/live_failure_suite/image_inputs.py")
        assert not any(commands[:masked])


def test_each_part_of_a_soak_has_an_install_a_report_and_a_token_of_its_own():
    text, doc = _load_workflow()
    job = doc["jobs"]["live-failure-suite"]
    assert job["strategy"] == {
        "fail-fast": False, "max-parallel": "${{ fromJSON(inputs.soak_parallel) }}",
        "matrix": {"entry": "${{ fromJSON(needs.matrix.outputs.entries) }}"}}
    assert doc.get("on", doc.get(True))["workflow_dispatch"]["inputs"]["soak_parallel"]["default"] == "3"
    assert (job["env"]["INSTALL_ID"], job["env"]["SOAK_PART"]) == (
        "${{ matrix.entry.install }}", "${{ matrix.entry.part }}")
    steps = str(job["steps"])
    assert "GITHUB_RUN_ID" not in steps and steps.count('--run-id "$INSTALL_ID"') == 4
    assert steps.count('--run-token "$INSTALL_ID-$GITHUB_RUN_ATTEMPT"') == 2
    [upload] = [step["with"] for step in job["steps"] if "upload-artifact" in str(step.get("uses"))]
    assert upload["name"] == "live-failure-suite-${{ matrix.entry.install }}-${{ github.run_attempt }}"


def test_the_plan_gives_a_soak_one_job_a_part_and_the_suite_one_job(capsys, monkeypatch):
    monkeypatch.setattr(command, "read_server_image", lambda _address: ServerImage("sha256:d", "1" * 40))
    asked = ["matrix", "--run-id", "52", "--stack-variant", "high-availability", "--server-image", "a.b/c@sha256:d"]
    assert command.main([*asked, "--case-set", "core"]) == 0
    assert capsys.readouterr().out == 'entries=[{"part": 0, "install": "52", "cases": ""}]\nparts=1\n'
    soak = [*asked, "--case-set", "soak", "--seed", "7", "--minutes", "170"]
    assert command.main([*soak, "--parallel", "3"]) == 0
    outputs = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    entries = json.loads(outputs["entries"])
    assert len(entries) == int(outputs["parts"]) > 1
    assert (outputs["digest"], outputs["source"]) == ("sha256:d", "1" * 40)
    assert entries[1] == {"part": 2, "install": install_id(52, 2)}
    for parallel in ("0", "5", "", "many"):
        assert command.main([*soak, "--parallel", parallel]) == 1


def test_groups_of_cases_run_side_by_side_on_installs_of_their_own(capsys):
    asked = ["matrix", "--run-id", "52", "--stack-variant", "high-availability", "--server-image", "a.b/c@sha256:d"]
    split = [*asked, "--bad-image-uri", BAD_IMAGE, "--case-set", "custom", "--parallel", "2", "--cases"]
    assert command.main([*split, "ecs_task_kill,expired_credential;upgrade_bad_image"]) == 0
    outputs = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert json.loads(outputs["entries"]) == [
        {"part": 1, "install": install_id(52, 1), "cases": "ecs_task_kill,expired_credential"},
        {"part": 2, "install": install_id(52, 2), "cases": "upgrade_bad_image"}]
    assert outputs["parts"] == "2"
    assert command.main([*split, "ecs_task_kill;upgrade_bad_image", "--case-set", "core"]) == 1
    assert command.main([*split, "ecs_task_kill;upgrade_bad_image", "--parallel", "5"]) == 1


@pytest.mark.parametrize("cases, reason", [
    ("ecs_task_kill;", "at least one case id"), (";", "at least one case id"),
    ("ecs_task_kill,; ecs_task_kill", "a case runs on one install only: ecs_task_kill"),
    ("ecs_task_kill;nope", "nope"), ("ecs_task_kill;mixed_load_rolling_update", "requires stack variant 'standard'"),
    ("ecs_task_kill;upgrade_good_image", "good_image_uri")])
def test_a_group_that_cannot_run_ends_the_run_before_any_install(capsys, cases, reason):
    assert command.main([
        "matrix", "--run-id", "52", "--stack-variant", "high-availability", "--server-image", BAD_IMAGE,
        "--case-set", "custom", "--parallel", "2", "--cases", cases]) == 1
    captured = capsys.readouterr()
    assert reason in captured.err and not captured.out


def test_a_trailing_comma_in_two_groups_is_no_repeated_case():
    assert command.main([
        "matrix", "--run-id", "52", "--stack-variant", "high-availability", "--server-image", BAD_IMAGE,
        "--case-set", "custom", "--parallel", "2", "--cases", "ecs_task_kill,;expired_credential,"]) == 0


def test_the_matrix_gets_the_images_that_the_cases_need():
    _, doc = _load_workflow()
    [plan] = [step["run"] for step in doc["jobs"]["matrix"]["steps"] if step.get("id") == "matrix"]
    assert '--good-image-uri "$GOOD_IMAGE_URI"' in plan and '--bad-image-uri "$BAD_IMAGE_URI"' in plan


def test_the_report_holds_how_the_sign_in_callback_was_registered_and_dropped():
    _, doc = _load_workflow()
    steps = doc["jobs"]["live-failure-suite"]["steps"]
    [upload] = [step["with"]["path"] for step in steps if "upload-artifact" in str(step.get("uses"))]
    kept = [step["env"][CALLBACK_SYNC_VARIABLE] for step in steps if "sync-callbacks" in str(step.get("run"))]
    assert kept == [f"{upload}/{CALLBACK_SYNC}", f"{upload}/sign-in-callback-dropped.json"]


def test_a_run_with_groups_of_cases_is_found_by_its_title_and_runs_the_cases_of_its_group():
    _, doc = _load_workflow()
    assert f"contains(inputs.cases, '{command.NEXT_INSTALL}') && '{SUITE_SIDE_BY_SIDE}' || ''" in " ".join(
        doc["run-name"].split())
    assert doc["jobs"]["live-failure-suite"]["env"]["CASES"] == "${{ matrix.entry.cases }}"


def test_installs_side_by_side_reserve_the_account_before_the_first_one():
    _, doc = _load_workflow()
    steps = doc["jobs"]["live-failure-suite"]["steps"]
    names = [step.get("name") for step in steps]
    reserve = names.index("Reserve the account for installs side by side")
    assert reserve < names.index(INSTALL_STEP) and "LEFTOVER_LIST_ROLE" in steps[reserve - 1]["with"]["role-to-assume"]
    assert {step["if"] for step in steps[reserve - 2:reserve + 1]} == {"matrix.entry.part != 0"}
    create = steps[names.index(INSTALL_STEP)]["run"]
    assert "--soak-run \"${{ matrix.entry.part != 0 && github.run_id || '' }}\"" in create


def test_the_deletion_is_part_of_the_record_that_the_soak_is_judged_by():
    _, doc = _load_workflow()
    steps = doc["jobs"]["live-failure-suite"]["steps"]
    names = [step.get("name") for step in steps]
    assert {*VERDICT_STEPS, INSTALL_STEP, EXPERIMENTS_STEP} <= set(names)
    added = names.index("Add the deletion to the soak's summary")
    deleted = names.index("Delete the install and prove nothing billable is left")
    assert deleted < added < names.index("Upload live failure suite report") < names.index(CHECK_STEP)
    assert steps[names.index(CHECK_STEP)]["if"] == "always() && inputs.case_set == 'soak'"


def test_a_verdict_only_reads_and_never_displaces_a_waiting_soak():
    _, doc = _load_workflow()
    verdict, suite = doc["jobs"]["soak-verdict"], doc["jobs"]["live-failure-suite"]
    assert verdict["permissions"] == {"actions": "read", "contents": "read"} and "environment" not in verdict
    assert "github.ref == 'refs/heads/trunk'" in verdict["if"] and suite["needs"] == "matrix"
    assert "github.ref == 'refs/heads/trunk'" in doc["jobs"]["matrix"]["if"]
    assert "inputs.case_set != 'soak-verdict'" in doc["jobs"]["matrix"]["if"]
    assert verdict["if"].startswith("always() && ") and verdict["needs"] == "live-failure-suite"
    assert "(inputs.case_set == 'soak' || inputs.case_set == 'soak-verdict')" in verdict["if"]
    assert "inputs.case_set == 'soak-verdict' && 'soak-verdict'" in doc["concurrency"]["group"]
    [judge] = [step for step in verdict["steps"] if "soak/command.py combine" in str(step.get("run", ""))]
    assert "pipefail" in judge["run"] and "${{" not in judge["run"]
    assert "fetch-depth" not in verdict["steps"][0]["with"]
    for name in ("claims", "rig_faults", "explanations"):
        assert judge["env"][f"SOAK_{name.upper()}"] == f"${{{{ inputs.soak_{name} }}}}"
        assert f'--{name.replace("_", "-")} "$SOAK_{name.upper()}"' in judge["run"]


def test_a_verdict_and_the_reports_it_rests_on_are_kept_equally_long():
    _, doc = _load_workflow()
    kept = [step["with"]["retention-days"] for job in doc["jobs"].values() for step in job["steps"]
            if "upload-artifact" in str(step.get("uses"))]
    assert kept == [90, 90]
