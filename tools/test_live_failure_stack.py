"""The live failure suite's own install: how it is created, deleted, and proved gone."""

from __future__ import annotations

from contextlib import redirect_stderr
import io
import json
from types import SimpleNamespace

import pytest

from gate_lane_role_fake import as_gate_lane
import live_failure_stack
from launch_stack_aws import AwsCommandError
from live_failure_suite.cases import CASES
from live_failure_suite.injectors import TargetContext, resolve_fis_template
from live_failure_suite.models import InjectionKind, StackVariant
from runs_itself_install import InstallConfig
from tools.live_failure_fakes import (
    ALARMS, CLUSTER, INSTALL_ID, RUN_ID, STACK_ID, STACK_NAME, FakeAws, World, fis_template)

ROLE = "arn:aws:iam::000000000000:role/HonuaGateCfn"
DATABASE = f"{STACK_NAME}-launchstack-x1-database-d1"
FIS_ID = STACK_ID.replace(STACK_NAME, f"{STACK_NAME}-fis")
OWN_TAGS = [{"Key": "HonuaGate", "Value": "true"}, {"Key": "HonuaGateAttempt", "Value": f"{RUN_ID}-1"},
            {"Key": "honua:stack-role", "Value": "ephemeral-test"}]


@pytest.fixture
def config(tmp_path):
    harness = tmp_path / "harness"
    return InstallConfig(
        run_id=RUN_ID, attempt="1", image="ghcr.io/honua-io/honua-server@sha256:" + "0" * 64, cfn_role_arn=ROLE,
        admin_email="ops@example.invalid", harness_dir=harness, journal_dir=tmp_path / "journal")


class Account:
    """What the lane role reads of CloudFormation, RDS and Logs, for stacks deleted unless a test says not."""

    def __init__(self) -> None:
        self.status = {STACK_ID: "CREATE_COMPLETE", INSTALL_ID: "CREATE_COMPLETE", FIS_ID: "CREATE_COMPLETE"}
        self.names = {STACK_NAME: STACK_ID, f"{STACK_NAME}-fis": FIS_ID}
        self.tags = OWN_TAGS
        self.protected: set[str] = set()
        self.retained: dict[str, str] = {}
        self.snapshots: list[dict] = []
        self.log_groups: list[dict] = []
        self.deleted: list[str] = []
        self._as_lane = as_gate_lane(self._answer)

    def __call__(self, *command: str) -> dict:
        return self._as_lane(*command)

    def _answer(self, _service: str, operation: str, *args: str) -> dict:
        if operation == "update-termination-protection":
            assert args[0] == "--no-enable-termination-protection"
            self.protected.discard(args[args.index("--stack-name") + 1])
            return {}
        options = dict(zip(args[::2], args[1::2]))
        return getattr(self, operation.replace("-", "_"))(options)

    def list_stacks(self, _options: dict) -> dict:
        return {"StackSummaries": [{"StackName": key.split("/")[1], "StackId": key, "StackStatus": status,
                                    "CreationTime": "2026-12-22T00:00:00Z"}
                                   for key, status in self.status.items()]}

    def describe_stacks(self, options: dict) -> dict:
        stack_id = self.names.get(options["--stack-name"], options["--stack-name"])
        if stack_id not in self.status:
            raise AwsCommandError("no such stack", error_code="ValidationError")
        return {"Stacks": [{"StackId": stack_id, "StackName": stack_id.split("/")[1],
                            "StackStatus": self.status[stack_id], "Tags": self.tags,
                            "EnableTerminationProtection": stack_id in self.protected}]}

    def delete_stack(self, options: dict) -> dict:
        stack_id = options["--stack-name"]
        if stack_id in self.protected:
            raise AwsCommandError("aws cloudformation delete-stack failed (ValidationError)", "ValidationError")
        self.deleted.append(stack_id)
        for gone in (stack_id, *([INSTALL_ID] if stack_id == STACK_ID else [])):
            self.status[gone] = "DELETE_COMPLETE"
        return {}

    def wait(self, _options: dict) -> dict:
        return {}

    def list_stack_resources(self, options: dict) -> dict:
        resources = {
            STACK_ID: [("LaunchStack", "AWS::CloudFormation::Stack", INSTALL_ID)],
            INSTALL_ID: [("Database", "AWS::RDS::DBInstance", DATABASE), ("Audit", "AWS::S3::Bucket", "audit")],
            FIS_ID: [("EcsTaskKill", "AWS::FIS::ExperimentTemplate", "EXT1")]}.get(options["--stack-name"], [])
        return {"StackResourceSummaries": [
            {"LogicalResourceId": name, "ResourceType": kind, "PhysicalResourceId": physical,
             "ResourceStatus": self.retained.get(name, "DELETE_COMPLETE")} for name, kind, physical in resources]}

    def describe_db_snapshots(self, options: dict) -> dict:
        assert options["--snapshot-type"] == "manual"
        return {"DBSnapshots": [item for item in self.snapshots
                                if item["DBInstanceIdentifier"] == options["--db-instance-identifier"]]}

    def describe_log_groups(self, options: dict) -> dict:
        return {"logGroups": [group for group in self.log_groups
                              if group["logGroupName"].startswith(options["--log-group-name-prefix"])]}


@pytest.fixture
def account(config):
    journal = live_failure_stack.Journal(config.journal_dir / "stacks.json")
    journal.record("install", name=STACK_NAME, id=STACK_ID)
    journal.record("experiments", name=f"{STACK_NAME}-fis", id=FIS_ID)
    return Account()


def test_teardown_deletes_the_experiments_first_and_proves_nothing_is_left(config, account):
    assert live_failure_stack.tear_down(config, account) == []
    assert account.deleted == [FIS_ID, STACK_ID]


@pytest.mark.parametrize("status", ["CREATE_FAILED", "UPDATE_ROLLBACK_FAILED"])
def test_a_failed_stack_is_deleted_in_the_first_pass(config, account, status):
    account.status[STACK_ID] = status
    account.wait = lambda _options: account.deleted.append("waited") or {}
    assert live_failure_stack.tear_down(config, account) == []
    assert account.deleted[:2] == [FIS_ID, STACK_ID]


def test_teardown_reports_a_resource_a_nested_stack_kept(config, account):
    account.retained = {"Audit": "DELETE_SKIPPED"}
    assert live_failure_stack.tear_down(config, account) == ["Audit (AWS::S3::Bucket) is DELETE_SKIPPED"]


def test_teardown_reports_snapshots_and_log_groups_of_this_install_only(config, account):
    account.snapshots = [{"DBSnapshotIdentifier": "final", "DBInstanceIdentifier": DATABASE},
                         {"DBSnapshotIdentifier": "foreign", "DBInstanceIdentifier": "honua-gate-7-db"}]
    account.log_groups = [
        {"logGroupName": f"/aws/lambda/{STACK_NAME}-LaunchStack-1-Fn"},
        {"logGroupName": f"/aws/lambda/{STACK_NAME}1-LaunchStack-1-Fn"},
        {"logGroupName": f"/aws/ecs/containerinsights/{STACK_NAME}-LaunchStack-1/performance", "retentionInDays": 1}]
    problems = live_failure_stack.tear_down(config, account)
    assert len(problems) == 2
    assert "final" in problems[0] and "retention unlimited" in problems[1]


def test_an_insights_log_group_that_never_expires_is_reported(config, account):
    account.log_groups = [{"logGroupName": f"/aws/ecs/containerinsights/{STACK_NAME}-LaunchStack-1/performance"}]
    assert len(live_failure_stack.tear_down(config, account)) == 1


def test_teardown_never_deletes_a_stack_of_another_run(config, account):
    account.tags = [{"Key": "HonuaGate", "Value": "true"}, {"Key": "HonuaGateAttempt", "Value": "7-1"}]
    problems = live_failure_stack.tear_down(config, account)
    assert account.deleted == []
    assert "does not belong to this run" in problems[0]


@pytest.mark.parametrize("role", ["install", "experiments"])
def test_the_request_itself_turns_protection_off_and_is_accepted(config, account, role):
    stack_id = {"install": STACK_ID, "experiments": FIS_ID}[role]
    account.protected = {stack_id}
    live_failure_stack.request_deletion(config, account, {"id": stack_id, "name": stack_id.split("/")[1]})
    assert (account.protected, account.deleted) == (set(), [stack_id])


@pytest.mark.parametrize("name", ["honua-dogfood", "honua-r11"])
@pytest.mark.parametrize("status", ["CREATE_COMPLETE", "UPDATE_IN_PROGRESS"])
@pytest.mark.parametrize("protected", [True, False])
def test_a_wrong_journal_id_and_this_runs_tags_do_not_reach_an_install_people_use(
        config, account, name, status, protected):
    foreign = STACK_ID.replace(STACK_NAME, name)
    cancelled = []

    def cancel(_options):
        cancelled.append(foreign)
        account.status[foreign] = "UPDATE_ROLLBACK_COMPLETE"
        return {}

    account.cancel_update_stack = cancel
    account._as_lane = account._answer
    account.status = {foreign: status}
    account.names = {name: foreign}
    account.protected = {foreign} if protected else set()
    live_failure_stack.Journal(config.journal_dir / "stacks.json").record("install", name=name, id=foreign)
    problems = live_failure_stack.tear_down(config, account)
    assert any("not named as a gate stack" in problem for problem in problems)
    assert (cancelled, account.deleted) == ([], [])
    assert account.protected == ({foreign} if protected else set())


def test_teardown_finds_by_name_a_stack_whose_creation_was_never_acknowledged(config):
    live_failure_stack.Journal(config.journal_dir / "stacks.json").record("install", name=STACK_NAME)
    account = Account()
    assert live_failure_stack.tear_down(config, account) == []
    assert account.deleted == [FIS_ID, STACK_ID]


def test_teardown_needs_no_journal_to_find_the_stacks_of_its_run(config):
    account = Account()
    assert live_failure_stack.tear_down(config, account) == []
    assert account.deleted == [FIS_ID, STACK_ID]


def listing(**stacks):
    return as_gate_lane(lambda *_: {"StackSummaries": [
        {"StackName": name.replace("_", "-"), "StackStatus": status} for name, status in stacks.items()]})


def test_an_install_never_starts_beside_another_gate_stack():
    live_failure_stack.require_no_other_install(listing(unrelated_7="CREATE_COMPLETE", honua_gate_7="DELETE_COMPLETE"))
    for name in ("honua_gate_7", "honua_gate_example_review_1"):
        with pytest.raises(live_failure_stack.ObservationError, match=f"{name.replace('_', '-')};"):
            live_failure_stack.require_no_other_install(listing(**{name: "CREATE_COMPLETE"}))


def test_only_the_other_parts_of_its_own_soak_may_be_live_beside_an_install():
    beside = {"honua_gate_5201_fis": "CREATE_COMPLETE"}
    live_failure_stack.require_no_other_install(listing(**beside), "52")
    for others, soak_run in ((beside, ""), (beside, "51"), ({**beside, "honua_gate_9": "CREATE_COMPLETE"}, "52")):
        with pytest.raises(live_failure_stack.ObservationError, match="another gate stack is live"):
            live_failure_stack.require_no_other_install(listing(**others), soak_run)


def test_an_install_is_created_only_after_the_look_for_others(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(live_failure_stack, "AwsCliAdapter", lambda _config: "aws")
    monkeypatch.setattr(live_failure_stack, "require_no_other_install", lambda aws, run: seen.append((aws.aws, run)))
    monkeypatch.setattr(live_failure_stack, "create_install", lambda *_unused: seen.append("created"))
    assert live_failure_stack.main([
        "create-install", "--run-id", "5201", "--soak-run", "52", "--image", "x", "--harness", "h",
        "--journal-dir", str(tmp_path)]) == 0
    assert seen == [("aws", "52"), "created"]


def test_teardown_accepts_a_stack_that_was_never_created(config):
    live_failure_stack.Journal(config.journal_dir / "stacks.json").record("install", name=STACK_NAME)
    account = Account()
    account.names, account.status = {}, {}
    assert live_failure_stack.tear_down(config, account) == []


def test_a_deleted_install_is_checked_even_when_its_id_was_never_recorded(config):
    account = Account()
    account.status = dict.fromkeys(account.status, "DELETE_COMPLETE")
    account.snapshots = [{"DBSnapshotIdentifier": "final", "DBInstanceIdentifier": DATABASE}]
    assert live_failure_stack.tear_down(config, account) == ["snapshot final remains"]
    assert account.deleted == []


def test_an_earlier_attempts_deleted_stack_is_no_problem(config):
    account = Account()
    account.status = dict.fromkeys(account.status, "DELETE_COMPLETE")
    account.tags = [{"Key": "HonuaGate", "Value": "true"}, {"Key": "HonuaGateAttempt", "Value": f"{RUN_ID}-0"}]
    assert live_failure_stack.tear_down(config, account) == []


def test_a_stack_is_found_by_name_when_the_account_cannot_be_listed(config):
    account = Account()

    def refuse(_options):
        raise AwsCommandError("aws cloudformation list-stacks failed (Throttling)", error_code="Throttling")

    account.list_stacks = refuse
    assert live_failure_stack.tear_down(config, account) == []
    assert account.deleted == [FIS_ID, STACK_ID]


def test_a_live_stack_that_cannot_be_read_is_never_taken_for_absent(config):
    account = Account()

    def refuse(_options):
        raise AwsCommandError("aws cloudformation describe-stacks failed (AccessDenied)", error_code="AccessDenied")

    account.describe_stacks = refuse
    problems = live_failure_stack.tear_down(config, account)
    assert {problem.split(" ")[0] for problem in problems} == {f"{STACK_NAME}-fis", STACK_NAME}
    assert account.deleted == []


def test_a_failed_deletion_is_reported_and_the_other_stack_still_goes(config, account):
    delete = account.delete_stack

    def refuse_experiments(options):
        if options["--stack-name"] == FIS_ID:
            raise AwsCommandError("aws cloudformation delete-stack failed (AccessDenied)", error_code="AccessDenied")
        return delete(options)

    account.delete_stack = refuse_experiments
    problems = live_failure_stack.tear_down(config, account)
    assert account.deleted == [STACK_ID]
    assert any("AccessDenied" in item for item in problems)


def test_the_install_request_carries_every_tag_the_experiments_and_the_reaper_match(config):
    request = live_failure_stack.install_request(config, StackVariant.STANDARD, {"HONUA_GATE_OIDC_CLIENT_ID": "id"})
    assert request.name == STACK_NAME
    assert request.tags == {
        "HonuaGate": "true", "HonuaGateAttempt": f"{RUN_ID}-1", "honua:qualification": "true", "honua:chaos-target": "true",
        "honua:stack-role": "ephemeral-test", "honua:lifecycle": "ephemeral", "honua:stack-variant": "standard",
        "honua:stack-name": STACK_NAME, "HonuaStack": STACK_NAME}
    assert request.parameters["OidcClientId"] == "id"
    assert "OidcAuthority" not in request.parameters


def test_an_install_that_signs_in_through_the_gate_pool_reads_its_groups_as_roles(config):
    external = live_failure_stack.install_request(
        config, StackVariant.STANDARD, {"HONUA_GATE_OIDC_AUTHORITY": "https://idp.example.test/pool"})
    assert external.parameters["OidcRoleClaimType"] == "cognito:groups"
    managed = live_failure_stack.install_request(config, StackVariant.STANDARD, {})
    assert not [name for name in managed.parameters if name.startswith("Oidc")]


def test_the_experiments_are_scoped_to_the_install_just_created(config):
    install = {"name": STACK_NAME, "id": STACK_ID, "variant": "standard"}
    request = live_failure_stack.experiments_request(config, as_gate_lane(FakeAws(World())), install)
    assert request.name == f"{STACK_NAME}-fis"
    assert request.parameters["TargetStackName"] == STACK_NAME
    assert request.parameters["TargetClusterArn"].endswith(f":cluster/{CLUSTER}")
    assert request.parameters["TargetServiceName"] == "server"
    assert request.parameters["ServiceErrorAlarmArn"].endswith(f":alarm:{ALARMS['OpsAlarmTarget5xx']}")
    assert request.parameters["PermissionsBoundaryArn"].endswith(":policy/HonuaGateFisBoundary")


FIS_CASES = [spec for spec in CASES.values()
             if spec.injection.kind in (InjectionKind.FIS_EXPERIMENT, InjectionKind.WORKER_MID_JOB)]


@pytest.mark.parametrize("spec", FIS_CASES, ids=lambda spec: spec.case_id)
def test_the_experiments_stack_tags_leave_every_tag_the_guard_reads_intact(config, spec):
    """CloudFormation lets a stack's tag replace a template's own tag of the same key."""
    variant = spec.required_stack_variant or StackVariant.STANDARD
    install = {"name": STACK_NAME, "id": STACK_ID, "variant": variant.value}
    stack_tags = live_failure_stack.experiments_request(config, as_gate_lane(FakeAws(World())), install).tags
    context = TargetContext(stack_name=STACK_NAME, region="us-east-1", stack_variant=variant, client_token="t")
    read_by_guard = context.required_fis_template_tags(spec)
    assert {**read_by_guard, **stack_tags}.items() >= read_by_guard.items()

    template = fis_template(spec.case_id, variant)
    stored = {"id": "EXT1", "tags": {**template["tags"], **stack_tags}}
    answers = {"list-experiment-templates": {"experimentTemplates": [stored]},
               "get-experiment-template": {"experimentTemplate": template}}
    assert resolve_fis_template(lambda _service, operation, *_args: answers[operation], spec, context)[0] == "EXT1"


def test_the_install_is_created_from_the_template_url_its_updates_will_use(config, monkeypatch):
    calls = []

    def answer(service, operation, *args):
        calls.append((service, operation, *args))
        return {"StackId": STACK_ID, "Stacks": [{}]}

    for step in ("validate_config", "build_disposable_template", "publish_bound_template"):
        monkeypatch.setattr(live_failure_stack, step, lambda *_: None)
    monkeypatch.setattr(live_failure_stack, "discover_installation", lambda *_: SimpleNamespace(origin="https://x"))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    live_failure_stack.create_install(config, as_gate_lane(answer), StackVariant.STANDARD)
    [published] = [call for call in calls if call[:2] == ("s3api", "put-object")]
    options = dict(zip(published[2::2], published[3::2]))
    url = f"https://{options['--bucket']}.s3.us-east-1.amazonaws.com/{options['--key']}"
    assert options["--key"].endswith("/ephemeral-test-stack.yaml")
    assert options["--body"].endswith("aws/cloudformation/chaos/ephemeral-test-stack.yaml")
    [created] = [call for call in calls if call[1] == "create-stack"]
    assert created[created.index("--template-url") + 1] == url
    assert json.loads((config.journal_dir / "stacks.json").read_text())["install"]["templateUrl"] == url


def test_a_stack_is_recorded_before_it_is_awaited(config, tmp_path):
    recorded = []

    def aws(_service, operation, *_args):
        if operation == "create-stack":
            return {"StackId": STACK_ID}
        raise AwsCommandError("wait failed")

    request = live_failure_stack.StackRequest(STACK_NAME, tmp_path / "t.yaml", ROLE, {}, {})
    with pytest.raises(live_failure_stack.ObservationError, match="was not created"):
        live_failure_stack.create(aws, request, lambda **facts: recorded.append(facts))
    assert recorded == [{"name": STACK_NAME}, {"id": STACK_ID}]


def test_the_disposable_template_is_built_from_the_customer_template(config):
    commands = []

    def run(command, **_options):
        commands.append(command)
        return SimpleNamespace(returncode=0)

    built = live_failure_stack.build_disposable_template(config, run)
    assert commands[0][1].endswith("aws/scripts/disposable_template.py")
    assert commands[0][3].endswith("container-product/deploy.yaml") and commands[0][-1] == str(built)
    with pytest.raises(live_failure_stack.ObservationError):
        live_failure_stack.build_disposable_template(config, lambda *_a, **_k: SimpleNamespace(returncode=1))


def test_teardown_problems_fail_the_command(config, account, monkeypatch, capsys):
    account.retained = {"Audit": "DELETE_SKIPPED"}
    monkeypatch.setattr(live_failure_stack, "AwsCliAdapter", lambda _config: account)
    monkeypatch.setenv("HONUA_GATE_CFN_ROLE_ARN", ROLE)
    arguments = ["tear-down", "--run-id", RUN_ID, "--image", config.image, "--harness", str(config.harness_dir),
                 "--journal-dir", str(config.journal_dir)]
    assert live_failure_stack.main(arguments) == 1
    assert "left behind" in capsys.readouterr().err
    account.retained = {}
    assert live_failure_stack.main(arguments) == 0
    assert json.loads((config.journal_dir / "stacks.json").read_text())["install"]["id"] == STACK_ID


def test_a_failed_creation_names_the_resource_that_failed_inside_the_nested_stack(tmp_path):
    events = {STACK_ID: ("LaunchStack", "Embedded stack was not created"), INSTALL_ID: ("Database", "no capacity left")}

    def aws(_service, operation, *args):
        if operation == "create-stack":
            return {"StackId": STACK_ID}
        if operation == "wait":
            raise AwsCommandError("wait failed")
        name, reason = events[args[1]]
        if operation == "describe-stack-events":
            return {"StackEvents": [
                {"LogicalResourceId": name, "ResourceStatus": "CREATE_FAILED", "ResourceStatusReason": reason}]}
        kind = "AWS::CloudFormation::Stack" if args[1] == STACK_ID else "AWS::RDS::DBInstance"
        return {"StackResourceSummaries": [{"LogicalResourceId": name, "ResourceType": kind,
                                            "PhysicalResourceId": INSTALL_ID, "ResourceStatus": "CREATE_FAILED"}]}

    request = live_failure_stack.StackRequest(STACK_NAME, tmp_path / "t.yaml", ROLE, {}, {})
    with pytest.raises(live_failure_stack.ObservationError, match="LaunchStack: Database: no capacity left"):
        live_failure_stack.create(aws, request, lambda **_facts: None)


@pytest.fixture
def hanging_update(account, monkeypatch) -> list[str]:
    """An update that ends only when it is cancelled, or after the first wait for it."""
    cancelled = []
    account.status[STACK_ID] = "UPDATE_IN_PROGRESS"

    def end_update(_options=None):
        account.status[STACK_ID] = "UPDATE_ROLLBACK_COMPLETE"
        cancelled.append(STACK_ID)
        return {}

    account.cancel_update_stack = end_update
    monkeypatch.setattr(live_failure_stack, "SYSTEM_CLOCK", live_failure_stack.Clock(
        monotonic=lambda: 0.0, sleep=lambda _seconds: account.status.update({STACK_ID: "UPDATE_COMPLETE"})))
    return cancelled


def test_teardown_cancels_a_hanging_update_before_it_deletes_the_stack(config, account, hanging_update):
    account._as_lane = account._answer
    assert live_failure_stack.tear_down(config, account) == []
    assert (hanging_update, account.deleted) == ([STACK_ID], [FIS_ID, STACK_ID])


def test_an_update_the_role_may_not_cancel_is_reported_and_waited_for(config, account, hanging_update):
    said = io.StringIO()
    with redirect_stderr(said):
        assert live_failure_stack.tear_down(config, account) == []
    assert (hanging_update, account.deleted) == ([], [FIS_ID, STACK_ID])
    assert "was not cancelled" in said.getvalue()


def test_teardown_never_cancels_an_update_of_another_run(config, account, hanging_update):
    account._as_lane = account._answer
    account.tags = [{"Key": "HonuaGate", "Value": "true"}, {"Key": "HonuaGateAttempt", "Value": "7-1"}]
    assert live_failure_stack.tear_down(config, account)
    assert (hanging_update, account.deleted) == ([], [])


@pytest.mark.parametrize("error", [
    AwsCommandError("aws logs describe-log-groups failed (Throttling)", error_code="Throttling"),
    RuntimeError("logs describe-log-groups did not end after 50 pages"),
])
def test_failed_log_group_check_preserves_stack_problems_and_writes_report(config, account, monkeypatch, tmp_path, error):
    delete = account.delete_stack

    def refuse_experiments(options):
        if options["--stack-name"] == FIS_ID:
            raise AwsCommandError("aws cloudformation delete-stack failed (AccessDenied)", error_code="AccessDenied")
        return delete(options)

    def fail_log_groups(_options):
        raise error

    account.delete_stack = refuse_experiments
    account.describe_log_groups = fail_log_groups
    problems = live_failure_stack.tear_down(config, account)
    assert any("AccessDenied" in item for item in problems)
    assert any(str(error) in item for item in problems)

    report_path = tmp_path / "teardown.json"
    monkeypatch.setattr(live_failure_stack, "AwsCliAdapter", lambda _config: account)
    monkeypatch.setenv("HONUA_GATE_CFN_ROLE_ARN", ROLE)
    rc = live_failure_stack.main([
        "tear-down", "--run-id", RUN_ID, "--image", config.image, "--harness", str(config.harness_dir),
        "--journal-dir", str(config.journal_dir), "--report", str(report_path),
    ])
    assert rc == 1
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["nothingLeft"] is False
    assert any("AccessDenied" in item for item in report["left"])
    assert any(str(error) in item for item in report["left"])


def test_log_group_check_keeps_earlier_leftovers_when_later_prefix_fails(config, account):
    def mixed_log_groups(options):
        prefix = options["--log-group-name-prefix"]
        if prefix.startswith("/aws/lambda/"):
            return {"logGroups": [{"logGroupName": f"/aws/lambda/{STACK_NAME}-fn"}]}
        if prefix.startswith("/honua/"):
            raise AwsCommandError("aws logs describe-log-groups failed (Throttling)", error_code="Throttling")
        return {"logGroups": []}

    account.describe_log_groups = mixed_log_groups
    problems = live_failure_stack.tear_down(config, account)
    assert any(f"/aws/lambda/{STACK_NAME}-fn" in item for item in problems)
    assert any("Throttling" in item for item in problems)


@pytest.mark.parametrize("code, is_kept", [("AccessDenied", True), ("LimitExceeded", False)])
def test_only_an_install_that_aws_refused_to_the_suite_keeps_the_refused_call(code, is_kept, monkeypatch, tmp_path):
    def answer(*_command):
        raise live_failure_stack.AwsCommandError(f"aws cloudformation list-stacks failed ({code})", code)

    monkeypatch.setattr(live_failure_stack, "AwsCliAdapter", lambda _config: answer)
    assert live_failure_stack.main([
        "create-install", "--run-id", "5201", "--attempt", "2", "--image", "x", "--harness", "h",
        "--journal-dir", str(tmp_path), "--evidence-dir", str(tmp_path / "report")]) == 1
    kept = tmp_path / "report/refused-call.json"
    assert kept.exists() is is_kept
    if is_kept:
        refusal = json.loads(kept.read_text(encoding="utf-8"))
        assert (refusal["command"], refusal["runToken"], refusal["stackName"]) == (
            "create-install", "5201-2", "honua-gate-5201")
        assert refusal["call"]["error"] == "AwsCommandError: aws cloudformation list-stacks failed (AccessDenied)"


def test_an_install_that_failed_after_a_refusal_it_could_do_without_is_not_put_down_to_it():
    def answer(*_command):
        raise AwsCommandError("aws logs describe-log-groups failed (AccessDenied)", "AccessDenied")

    aws = live_failure_stack.RecordedAws(answer, live_failure_stack.SYSTEM_CLOCK)
    with pytest.raises(AwsCommandError) as refused:
        aws("logs", "describe-log-groups")
    assert aws.refusal_behind(refused.value).called == "logs describe-log-groups"
    assert aws.refusal_behind(live_failure_stack.ObservationError("LaunchStack: Database: no capacity left")) is None
