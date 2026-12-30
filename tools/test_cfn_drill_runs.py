"""The restore and upgrade drills from install to proof, against an in-memory account seen as the gate lane sees it."""
from __future__ import annotations

from dataclasses import replace
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

import cfn_drill_stacks
from booted_restore_proof import build_booted_receipts
from cfn_drill_fakes import OPERATOR_KEY, OPERATOR_KEY_ID, OPERATOR_SESSION, FakeAccount, install_template
from cfn_drill_proof import Candidate, ProofError
from cfn_drill_runs import (
    require_live_credentials,
    restore_proof,
    return_to_earlier_release,
    seed,
    upgrade_proof,
    upgrade_to_candidate,
    verify_restored,
)
from cfn_drill_stacks import (
    Drill,
    create_restored,
    create_source,
    has_stopped,
    open_restored,
    run_restore_steps,
    snapshot_source,
    tear_down,
)
from cfn_upgrade_proof import UpgradePath, build_upgrade_receipts
from drill_service import DrillLayer, write_and_read_back
from gate_restored_databases import RESTORES_DATABASE_TAG
from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError
import live_failure_stack
from live_failure_stack import Journal
from live_failure_suite.service_api import ServiceApi, ServiceError
from live_failure_suite.waiting import StepTimeout
from restore_steps import COPY_FILES_CODE, INVALIDATION_SCRIPT
import run_cfn_upgrade_dr_drill as cli
from runs_itself_install import InstallConfig

CANDIDATE = Candidate("a" * 40, "sha256:" + "1" * 64, "sha256:" + "2" * 64, "sha256:" + "3" * 64)
PRIOR = "sha256:" + "4" * 64
REPOSITORY = "ghcr.io/honua-io/honua-server@"
OLD_CREDENTIALS = (OPERATOR_KEY, OPERATOR_KEY_ID, OPERATOR_SESSION)
NEW_KEY = "restored-key"


@pytest.fixture
def account(monkeypatch):
    account = FakeAccount()
    monkeypatch.setattr(cfn_drill_stacks, "build_disposable_template", _write_template)
    monkeypatch.setattr(cfn_drill_stacks, "publish_bound_template", lambda config, built: account.templates.update(
        {config.template_url: json.loads(built.read_text())}))
    monkeypatch.setattr(live_failure_stack, "SYSTEM_CLOCK", account.time.clock())
    return account


def _write_template(config):
    built = config.journal_dir / "disposable.json"
    built.write_text((config.harness_dir / "template.json").read_text())
    return built


def installer_checkout(directory, template):
    """One release's installer: a commit with its own template."""
    directory.mkdir(exist_ok=True)
    (directory / "template.json").write_text(json.dumps(template))
    git = ["git", "-C", str(directory), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for command in (["init", "-q"], ["add", "."], ["commit", "-q", "--allow-empty", "-m", directory.name]):
        subprocess.run([*git, *command], check=True)
    return subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def make_drill(account, tmp_path):
    def make(digest=CANDIDATE.arm64_digest):
        installer_checkout(tmp_path / "harness", install_template(RetiredSetting="old"))
        config = InstallConfig(
            run_id="42", attempt="1", image=REPOSITORY + digest, harness_dir=tmp_path / "harness",
            journal_dir=tmp_path / "journal", cfn_role_arn="arn:aws:iam::000000000000:role/HonuaGateCfn",
            admin_email="ops@example.invalid")
        return Drill(config, account, Journal(config.journal_dir / "drill.json"), account.time.clock())
    return make


def service(drill, role, key=OPERATOR_KEY):
    return ServiceApi(drill.facts(role)["url"], key, drill.aws.service.send)


def restore(drill):
    """Everything up to the restored server being open."""
    create_source(drill, {})
    seed(drill, service(drill, "source"))
    require_live_credentials(service(drill, "source"), OPERATOR_SESSION)
    snapshot_source(drill)
    create_restored(drill, {})
    run_restore_steps(drill)
    open_restored(drill)


def verify(drill):
    drill.aws.stacks[drill.name("restored")].data.keys[NEW_KEY] = "restored-key-id"
    verify_restored(drill, service(drill, "restored", NEW_KEY), OLD_CREDENTIALS)


def delete_everything(drill):
    for role in drill.names:
        drill.journal.record(f"teardown-{role}", left=tear_down(drill, role))


def test_the_restore_drill_ends_in_a_proof_its_verifier_accepts(make_drill):
    drill = make_drill()
    restore(drill)
    verify(drill)
    delete_everything(drill)
    proof = restore_proof(drill, CANDIDATE)
    receipts = build_booted_receipts(proof, CANDIDATE)
    assert [item["row"] for item in receipts] == ["operates-restore", "recovery-operates-restore"]
    assert proof["rdsRestore"]["rtoSeconds"] == 600
    assert proof["rdsRestore"]["serviceRecoverySeconds"] > 1500
    assert proof["rdsRestore"]["preSnapshotFeatureCount"] == 3 and proof["serverBoot"]["filesCopied"] == 1
    assert drill.aws.snapshots == {} and {item.status for item in drill.aws.stacks.values()} == {"DELETE_COMPLETE"}


def test_the_restored_stack_uses_the_documented_restore_parameters_and_starts_closed(make_drill):
    drill = make_drill()
    create_source(drill, {})
    snapshot_source(drill)
    create_restored(drill, {})
    given = drill.aws.stacks[drill.name("restored")].parameters
    source = drill.aws.stacks[drill.name("source")].outputs
    assert given["RestoreSnapshotIdentifier"] in drill.aws.snapshots and given["MinTasks"] == "0"
    assert (given["RestoreSecretArns"], given["WrappingKmsKeyArns"]) == (
        source["RestoreSecretArns"], source["WrappingKmsKeyArns"])


def lose_a_feature(stack):
    stack.data.features.pop("2", None)


def lose_the_files(stack):
    stack.files["attachments/native/one"] = b"other bytes"


def restore_old_sessions(stack):
    stack.data.sessions.add(OPERATOR_SESSION)


@pytest.mark.parametrize(("damage", "reason"), [
    (lose_a_feature, "feature counts"),
    (lose_the_files, "restoredObjectStorageConnected"),
    (restore_old_sessions, "priorSessionsInvalidated"),
])
def test_a_restored_server_that_differs_gets_no_receipt(make_drill, damage, reason):
    drill = make_drill()
    restore(drill)
    damage(drill.aws.stacks[drill.name("restored")])
    verify(drill)
    delete_everything(drill)
    with pytest.raises(ProofError, match=reason):
        build_booted_receipts(restore_proof(drill, CANDIDATE), CANDIDATE)


def test_credentials_that_were_not_counted_as_deleted_get_no_receipt(make_drill):
    drill = make_drill()
    drill.aws.invalidation_health = "UNHEALTHY"
    restore(drill)
    verify(drill)
    delete_everything(drill)
    with pytest.raises(ProofError, match="priorCredentialsInvalidated"):
        build_booted_receipts(restore_proof(drill, CANDIDATE), CANDIDATE)


def test_the_restore_steps_do_not_run_next_to_a_serving_server(make_drill):
    drill = make_drill()
    create_source(drill, {})
    snapshot_source(drill)
    create_restored(drill, {})
    drill.aws.stacks[drill.name("restored")].parameters["MinTasks"] = "1"
    with pytest.raises(StepTimeout, match="the restored server to stop"):
        run_restore_steps(drill)


def test_a_server_told_to_stop_between_two_lists_has_not_stopped(make_drill):
    drill = make_drill()
    create_source(drill, {})
    source = drill.aws.stacks[drill.name("source")]
    listed = []

    def scale_to_zero_after_the_first_list(command):
        if command[1] == "list-tasks":
            listed.append(command)
            if len(listed) == 2:
                source.parameters["MinTasks"] = "0"

    drill.aws.before_call = scale_to_zero_after_the_first_list
    assert not has_stopped(drill, "source")


def test_a_throttled_read_does_not_end_the_wait_for_an_update(make_drill):
    drill = make_drill(PRIOR)
    drill.aws.throttled_reads = 3
    upgrade(drill)
    assert drill.facts("upgrade")["image"] == CANDIDATE.arm64_digest and drill.aws.throttled_reads == 0


def test_the_drill_starts_only_without_another_install_and_tags_its_stack_for_the_reaper(make_drill):
    drill = make_drill()
    create_source(drill, {})
    assert {"Key": RESTORES_DATABASE_TAG, "Value": "true"} in drill.aws.stacks[drill.name("source")].tags
    with pytest.raises(ObservationError, match="another gate stack is live"):
        create_source(drill, {})


def test_a_log_group_left_behind_is_reported(make_drill):
    drill = make_drill()
    create_source(drill, {})
    drill.aws.log_groups = [f"/honua/{drill.name('source')}/server"]
    assert "log group" in tear_down(drill, "source")[0]


def test_the_invalidation_keeps_the_revocation_markers():
    kept = "kind <> 'PortalPrincipalRevocation'"
    assert INVALIDATION_SCRIPT.count("honua.security_tokens WHERE " + kept) == INVALIDATION_SCRIPT.count("honua.security_tokens") == 2


def test_dead_credentials_on_the_source_stop_the_drill(make_drill):
    drill = make_drill()
    create_source(drill, {})
    with pytest.raises(ObservationError, match="does not accept the operator's session"):
        require_live_credentials(service(drill, "source"), "another-session")


def test_a_collection_that_nothing_created_takes_no_features(make_drill):
    drill = make_drill()
    create_source(drill, {})
    with pytest.raises(ServiceError, match="answered 404"):
        write_and_read_back(service(drill, "source"), DrillLayer("7", ""))


def test_the_layer_is_used_only_once_its_queued_publishing_has_ended(make_drill):
    drill = make_drill()
    create_source(drill, {})
    drill.aws.service.queues_publishing = True
    seed(drill, service(drill, "source"))
    assert drill.facts("baseline")["layer"]["collection"] == "7"


def candidate_drill(drill):
    """The same run as its upgrade step sees it: the candidate's image and installer checkout."""
    harness = drill.config.harness_dir.with_name("candidate-harness")
    installer_checkout(harness, install_template(NewSetting="on"))
    return replace(drill, config=replace(drill.config, image=REPOSITORY + CANDIDATE.arm64_digest, harness_dir=harness))


def upgrade(drill):
    create_source(drill, {})
    seed(drill, service(drill, "source"))
    upgrade_to_candidate(candidate_drill(drill), service(drill, "source"))
    return_to_earlier_release(drill, service(drill, "source"))


def upgrade_path(drill):
    commits = (cfn_drill_stacks.checked_out_commit(replace(drill.config, harness_dir=drill.config.harness_dir.with_name(name)))
               for name in ("harness", "candidate-harness"))
    return UpgradePath(PRIOR, *commits)


def test_the_upgrade_drill_ends_in_a_proof_its_verifier_accepts(make_drill):
    drill = make_drill(PRIOR)
    upgrade(drill)
    delete_everything(drill)
    proof = upgrade_proof(drill, CANDIDATE)
    receipt, = build_upgrade_receipts(proof, CANDIDATE, upgrade_path(drill))
    assert receipt["row"] == "operates-8-upgrade" and proof["cfnUpgrade"]["readsDuringRollback"]["total"] >= 20


def test_the_upgrade_drill_moves_the_stack_between_the_templates_of_both_releases(make_drill):
    drill = make_drill(PRIOR)
    create_source(drill, {})
    seed(drill, service(drill, "source"))
    source = drill.aws.stacks[drill.name("source")]
    assert source.parameters["RetiredSetting"] == "old" and "NewSetting" not in source.parameters
    upgrade_to_candidate(candidate_drill(drill), service(drill, "source"))
    assert source.template == install_template(NewSetting="on") and source.parameters["NewSetting"] == "on"
    assert "RetiredSetting" not in source.parameters and source.parameters["DeletionProtection"] == "false"
    return_to_earlier_release(drill, service(drill, "source"))
    assert source.template == install_template(RetiredSetting="old") and source.image == PRIOR


def test_a_refused_change_set_changes_nothing_and_says_why(make_drill):
    drill = make_drill(PRIOR)
    create_source(drill, {})
    seed(drill, service(drill, "source"))
    drill.aws.change_set_refusal = "Parameters: [NewSetting] must have values, password=hunter2-value"
    with pytest.raises(ObservationError, match=r"refused the change set: Parameters: \[NewSetting\] must have") as refused:
        upgrade_to_candidate(candidate_drill(drill), service(drill, "source"))
    assert "hunter2" not in str(refused.value)
    assert drill.aws.stacks[drill.name("source")].image == PRIOR


def test_a_read_that_fails_while_tasks_are_replaced_gets_no_receipt(make_drill):
    drill = make_drill(PRIOR)

    def refuse_once(stack):
        if stack.status == "UPDATE_IN_PROGRESS" and not refused:
            refused.append(stack.name)
            raise ConnectionError("connection refused")

    refused = []
    drill.aws.service.before_answer = refuse_once
    upgrade(drill)
    delete_everything(drill)
    with pytest.raises(ProofError, match="readsDuringUpgrade.failed: 1"):
        build_upgrade_receipts(upgrade_proof(drill, CANDIDATE), CANDIDATE, upgrade_path(drill))


def test_teardown_finds_the_stacks_by_name_when_the_journal_is_lost(make_drill):
    drill = make_drill()
    restore(drill)
    lost = Drill(drill.config, drill.aws, Journal(drill.config.journal_dir / "empty.json"), drill.clock)
    assert [tear_down(lost, role) for role in lost.names] == [[], [], []]
    assert drill.aws.snapshots == {}
    deleted = [call[call.index("--stack-name") + 1].split("/")[1] for call in drill.aws.calls if call[1] == "delete-stack"]
    assert deleted == [drill.name("steps"), drill.name("restored"), drill.name("source")]


def test_a_teardown_that_leaves_something_is_red_and_gets_no_receipt(make_drill):
    drill = make_drill()
    restore(drill)
    verify(drill)
    drill.aws.kept_on_delete[f"{drill.name('source')}-database-x"] = "DELETE_SKIPPED"
    for role in ("steps", "restored"):
        cli.tear_down_step(drill, SimpleNamespace(role=role))
    with pytest.raises(ObservationError, match="left behind: Database"):
        cli.tear_down_step(drill, SimpleNamespace(role="source"))
    with pytest.raises(ProofError, match="cleanup.left"):
        build_booted_receipts(restore_proof(drill, CANDIDATE), CANDIDATE)


def test_a_teardown_that_never_reported_gets_no_receipt(make_drill):
    drill = make_drill()
    restore(drill)
    verify(drill)
    drill.journal.record("teardown-restored", left=[])
    with pytest.raises(ProofError, match="alwaysRan"):
        build_booted_receipts(restore_proof(drill, CANDIDATE), CANDIDATE)


@pytest.mark.parametrize("missing", ["HonuaGate", "HonuaGateAttempt"])
def test_the_drill_never_updates_a_stack_that_lost_a_gate_tag(make_drill, missing):
    """The update sends the gate tag itself, so it would mark the stack as a gate stack."""
    drill = make_drill()
    create_source(drill, {})
    snapshot_source(drill)
    create_restored(drill, {})
    restored = drill.aws.stacks[drill.name("restored")]
    restored.tags = [tag for tag in restored.tags if tag["Key"] != missing]
    with pytest.raises(ObservationError, match="tags of a gate run"):
        open_restored(drill)
    assert "update-stack" not in [call[1] for call in drill.aws.calls]


def test_teardown_leaves_the_stack_of_another_attempt_alone(make_drill):
    drill = make_drill()
    create_source(drill, {})
    drill.aws.stacks[drill.name("source")].tags = [{"Key": "HonuaGateAttempt", "Value": "42-2"}]
    assert "does not belong to this run" in tear_down(drill, "source")[0]
    assert "delete-stack" not in [call[1] for call in drill.aws.calls]


def cancel_while_the_restored_stack_is_created(drill):
    create_source(drill, {})
    snapshot_source(drill)
    drill.aws.interrupted = True
    with pytest.raises(KeyboardInterrupt):
        create_restored(drill, {})
    drill.aws.interrupted = False


def test_a_run_cancelled_while_a_stack_is_created_leaves_nothing(make_drill):
    drill = make_drill()
    cancel_while_the_restored_stack_is_created(drill)
    before = drill.aws.time.now
    assert [tear_down(drill, role) for role in drill.names] == [[], [], []]
    assert drill.aws.time.now - before < 60, "the deletion waited for the creation"


def test_the_source_stays_while_a_stack_restored_from_it_still_needs_its_keys(make_drill):
    drill = make_drill()
    cancel_while_the_restored_stack_is_created(drill)
    assert tear_down(drill, "source") == [f"{drill.name('source')} is kept: {drill.name('restored')} still uses it"]
    assert "delete-stack" not in [call[1] for call in drill.aws.calls]


@pytest.mark.parametrize("command", [
    ("secretsmanager", "get-secret-value", "--secret-id", "honua-gate-42-src-AdminSecret"),
    ("ecs", "describe-task-definition", "--task-definition", "honua-gate-42-src-ServerTask"),
])
def test_the_account_refuses_what_the_lane_may_not_read(account, command):
    with pytest.raises(AwsCommandError, match="AccessDenied"):
        account(*command)


def test_the_measurements_leave_out_the_account_and_the_hosts(make_drill, tmp_path):
    drill = make_drill()
    restore(drill)
    verify(drill)
    cli.measurements_step(drill, SimpleNamespace(out=tmp_path / "out"))
    text = (tmp_path / "out" / cli.JOURNAL_FILE).read_text()
    assert "000000000000" not in text and ".example.invalid" not in text and OPERATOR_SESSION not in text
    moved = Drill(drill.config, drill.aws, Journal(tmp_path / "out" / cli.JOURNAL_FILE), drill.clock)
    delete_everything(moved)
    build_booted_receipts(restore_proof(moved, CANDIDATE), CANDIDATE)


def test_the_steps_template_keeps_the_owner_password_inside_the_container(make_drill):
    drill = make_drill()
    restore(drill)
    template = json.loads((drill.config.journal_dir / "restore-steps.json").read_text())
    container, = template["Resources"]["InvalidationTask"]["Properties"]["ContainerDefinitions"]
    assert container["Image"] == "client@sha256:5" and [item["Name"] for item in container["Secrets"]] == ["PGPASSWORD"]
    assert "PASSWORD" not in json.dumps(container["Environment"]) and "Secret" not in json.dumps(template["Outputs"])
    assert "PermissionsBoundary" in template["Resources"]["CopyRole"]["Properties"]


def test_the_copy_leaves_the_audit_chain_head_behind(monkeypatch):
    copied, pages = [], [{"Contents": [{"Key": "attachments/a"}]}, {"Contents": [{"Key": "x/audit-chain/head.json"}, {"Key": "b"}]}]
    s3 = SimpleNamespace(get_paginator=lambda _name: SimpleNamespace(paginate=lambda Bucket: pages),
                         copy_object=lambda **request: copied.append(request["Key"]))
    sent = []
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda _name: s3))
    monkeypatch.setitem(sys.modules, "cfnresponse", SimpleNamespace(
        SUCCESS="SUCCESS", FAILED="FAILED", send=lambda *answer: sent.append(answer[2:4])))
    code = {}
    exec(COPY_FILES_CODE, code)
    event = {"RequestType": "Create", "ResourceProperties": {"Source": "from", "Target": "to"}}
    code["handler"](event, None)
    assert copied == ["attachments/a", "b"] and sent == [("SUCCESS", {"Copied": "2"})]
