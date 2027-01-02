#!/usr/bin/env python3
"""Creates the throwaway install the live failure suite breaks, deletes it, and proves nothing billable is left."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Sequence

from cfn_template import parse_template_body
from gate_reservation import is_of_soak
from gate_stack_protection import require_disposable_gate_stack, turn_off_termination_protection
from gate_stacks import DELETED, listed_gate_stacks, live_gate_stack_names
from launch_stack_aws import GATE_ROLE_CLAIM, STACK_CAPABILITIES, AwsCliAdapter, AwsCommandError
from launch_stack_observations import ObservationError, require
from live_failure_evidence import collect
from live_failure_suite import fault_agent
from live_failure_suite.assertions import redact_value
from live_failure_suite.aws_calls import REFUSAL_FILE, RecordedAws, RefusedCall, all_pages
from live_failure_suite.gate_stack import discover_installation
from live_failure_suite.models import GATE_STACK_NAME_RE, StackVariant
from live_failure_suite.waiting import Clock, Deadline
from native_ecs_attempt import RetryableStackRead
from reap_gate_stacks import delete_stack, retained_snapshots
from runs_itself_install import InstallConfig, failure_reasons, publish_bound_template, validate_config

DISPOSABLE_BUILDER = Path("aws/scripts/disposable_template.py")
CUSTOMER_TEMPLATE = Path("aws/cloudformation/container-product/deploy.yaml")
INSTALL_TEMPLATE = Path("aws/cloudformation/chaos/ephemeral-test-stack.yaml")
EXPERIMENTS_TEMPLATE = Path("aws/cloudformation/chaos/fis-experiments.yaml")
HARD_KILL_EXPERIMENT = Path(__file__).parent / "live_failure_suite/hard-kill-experiment.yaml"
# The other experiments need these too; the hard-kill template has only one, against a task.
ONLY_OTHER_EXPERIMENTS_TAKE = frozenset({
    "TargetStackVariant", "TargetDatabaseArn", "TargetDatabaseInstanceIdentifier", "BudgetNotificationEmail"})
BUILD_TIMEOUT_SECONDS = 300
CREATE_TIMEOUT_MINUTES = 50
CONTAINER_INSIGHTS_RETENTION_DAYS = 1
NESTED_STACK = "AWS::CloudFormation::Stack"
INSIGHTS_LOG_GROUPS = "/aws/ecs/containerinsights/{name}-"
LOG_GROUPS = (INSIGHTS_LOG_GROUPS, "/aws/lambda/{name}-", "/aws/rds/instance/{name}-", "/honua/{name}-", "/honua/{name}/",
              "/aws/vendedlogs/honua/{name}-", "aws-waf-logs-{name}-")
SETTLE_SECONDS = 15 * 60
SYSTEM_CLOCK = Clock()
OIDC_PARAMETERS = {
    "OidcAuthority": "HONUA_GATE_OIDC_AUTHORITY",
    "OidcClientId": "HONUA_GATE_OIDC_CLIENT_ID",
    "OidcClientSecretArn": "HONUA_GATE_OIDC_CLIENT_SECRET_ARN",
}
HARD_KILL_OIDC_PARAMETERS = {
    "OidcAuthority": "HONUA_GATE_OIDC_AUTHORITY",
    "OidcClientId": "HONUA_GATE_HARD_KILL_OIDC_CLIENT_ID",
    "OidcClientSecretArn": "HONUA_GATE_HARD_KILL_OIDC_CLIENT_SECRET_ARN",
}


@dataclass(frozen=True)
class StackRequest:
    """One stack to create, from a template file or, when it is too large to send, from its published URL."""
    name: str
    template: Path | str
    role_arn: str
    parameters: dict[str, str]
    tags: dict[str, str]


def stack_names(config: InstallConfig) -> dict[str, str]:
    install = f"honua-gate-{config.run_id}"
    return {"experiments": f"{install}-fis", "install": install}


class Journal:
    """The ids of every stack this run created, written as soon as each is known, for teardown to read."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.stacks: dict[str, dict[str, Any]] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def record(self, role: str, **facts: Any) -> None:
        self.stacks.setdefault(role, {}).update(facts)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(self.stacks, indent=2) + "\n", encoding="utf-8")


def as_argument(values: dict[str, str], names: tuple[str, str]) -> str:
    """One JSON list, because the CLI's short form splits a value that contains a comma."""
    key, value = names
    return json.dumps([{key: name, value: text} for name, text in values.items()])


def template_argument(template: Path | str) -> tuple[str, str]:
    return ("--template-url", template) if isinstance(template, str) else ("--template-body", f"file://{template}")


def creation_failures(aws: Any, stack_id: str) -> str:
    """The failed resources of a stack and of every nested stack that failed, whose own events alone name them."""
    reasons = [failure_reasons(aws, stack_id)]
    try:
        resources = all_pages(aws, ("cloudformation", "list-stack-resources", "--stack-name", stack_id),
                              "StackResourceSummaries")
    except (AwsCommandError, RetryableStackRead):
        return "; ".join([*reasons, "nested stacks unreadable"])
    reasons += [f"{item['LogicalResourceId']}: {creation_failures(aws, item['PhysicalResourceId'])}"
                for item in resources if item["ResourceType"] == NESTED_STACK and item.get("PhysicalResourceId")
                and item["ResourceStatus"].endswith("_FAILED")]
    return "; ".join(reasons)


def create(aws: Any, request: StackRequest, record: Callable[..., None]) -> dict[str, Any]:
    record(name=request.name)
    created = aws(
        "cloudformation", "create-stack", "--stack-name", request.name,
        *template_argument(request.template), "--role-arn", request.role_arn,
        "--capabilities", *STACK_CAPABILITIES, "--timeout-in-minutes", str(CREATE_TIMEOUT_MINUTES),
        "--on-failure", "DO_NOTHING",
        "--parameters", as_argument(request.parameters, ("ParameterKey", "ParameterValue")),
        "--tags", as_argument(request.tags, ("Key", "Value")))
    stack_id = str(created.get("StackId") or "")
    require(bool(stack_id), f"CreateStack returned no id for {request.name}")
    record(id=stack_id)
    try:
        aws("cloudformation", "wait", "stack-create-complete", "--stack-name", stack_id)
    except AwsCommandError as error:
        raise ObservationError(f"{request.name} was not created: {creation_failures(aws, stack_id)}") from error
    return aws("cloudformation", "describe-stacks", "--stack-name", stack_id)["Stacks"][0]


def build_disposable_template(config: InstallConfig, run: Callable[..., Any] = subprocess.run) -> Path:
    built = config.journal_dir / "disposable.json"
    completed = run(
        [sys.executable, str(config.harness_dir / DISPOSABLE_BUILDER),
         "--template", str(config.harness_dir / CUSTOMER_TEMPLATE), "--out", str(built)],
        capture_output=True, text=True, timeout=BUILD_TIMEOUT_SECONDS, check=False)
    require(completed.returncode == 0, "the disposable template could not be built")
    return built


def require_no_other_install(aws: Any, soak_run: str = "") -> None:
    """Concurrent installs share the account's threat detector and configuration recorder, and deleting one
    install removes them from the other. Any gate stack may hold them, whoever made it and whatever it is called.
    Only the parts of one soak live side by side, after gate_reservation found that no install owns the two."""
    live = {name for name in live_gate_stack_names(aws) if not (soak_run and is_of_soak(name, soak_run))}
    require(not live, f"another gate stack is live: {', '.join(sorted(live))}; run again when it is gone")


def sign_in_parameters(environ: dict[str, str]) -> dict[str, str]:
    given = {parameter: environ[variable] for parameter, variable in OIDC_PARAMETERS.items() if environ.get(variable)}
    return {**given, "OidcRoleClaimType": GATE_ROLE_CLAIM} if given else {}


def hard_kill_sign_in_parameters(environ: dict[str, str]) -> dict[str, str]:
    """All of them, because an install without them makes its own user pool, in which the suite has no user."""
    missing = [variable for variable in HARD_KILL_OIDC_PARAMETERS.values() if not environ.get(variable)]
    if missing:
        raise ValueError(f"the hard-kill install needs {', '.join(missing)}")
    given = {parameter: environ[variable] for parameter, variable in HARD_KILL_OIDC_PARAMETERS.items()}
    return {**given, "OidcRoleClaimType": GATE_ROLE_CLAIM}


def install_request(config: InstallConfig, variant: StackVariant, environ: dict[str, str]) -> StackRequest:
    name = stack_names(config)["install"]
    hard_kill = variant is StackVariant.HARD_KILL
    parameters = {
        "TemplateUrl": template_url(config, hard_kill_template_key(config)) if hard_kill else config.template_url,
        "ServerImageUri": config.image, "StackVariant": variant.template_value,
        "MaxTtlHours": "6", "RunId": config.run_id, "AdminEmail": config.admin_email,
        "OpsNotificationEmail": config.admin_email,
        **(hard_kill_sign_in_parameters(environ) if hard_kill else sign_in_parameters(environ))}
    if hard_kill:
        fault_agent.refuse_outside_secrets(parameters)
    # The installer's update script adds HonuaStack to an update that lacks it, which would then change every resource.
    return StackRequest(name, template_url(config, install_template_key(config)), config.cfn_role_arn, parameters, {
        **owner_tags(config), "HonuaStack": name, "honua:qualification": "true", "honua:chaos-target": "true",
        "honua:stack-role": "ephemeral-test", "honua:lifecycle": "ephemeral",
        "honua:stack-variant": variant.template_value, "honua:stack-name": name,
        **(fault_agent.VARIANT_TAG if hard_kill else {})})


def install_template_key(config: InstallConfig) -> str:
    return f"templates/{config.template_version}/{INSTALL_TEMPLATE.name}"


def hard_kill_template_key(config: InstallConfig) -> str:
    return f"templates/{config.template_version}/hard-kill.yaml"


def template_url(config: InstallConfig, key: str) -> str:
    return f"https://{config.template_bucket}.s3.{config.region}.amazonaws.com/{key}"


def upload_template(config: InstallConfig, aws: Any, template: tuple[str, Path]) -> None:
    key, path = template
    aws("s3api", "put-object", "--bucket", config.template_bucket, "--key", key,
        "--body", str(path), "--content-type", "application/yaml")


def publish_install_template(config: InstallConfig, aws: Any) -> None:
    """The installer's update script takes a template by its URL only."""
    upload_template(config, aws, (install_template_key(config), config.harness_dir / INSTALL_TEMPLATE))


def publish_hard_kill_template(config: InstallConfig, aws: Any) -> dict[str, Any]:
    """Made from the gate copy that the installer has checked and published, so everything else in it is the same.
    Returns how it differs from a customer's."""
    published, changed = config.journal_dir / "published.yaml", config.journal_dir / "hard-kill.yaml"
    aws("s3api", "get-object", "--bucket", config.template_bucket,
        "--key", f"templates/{config.template_version}/{CUSTOMER_TEMPLATE.name}", str(published))
    customer = parse_template_body(published.read_text(encoding="utf-8"))
    template = fault_agent.add_fault_agent(customer, stack_names(config)["install"])
    changed.write_text(json.dumps(template), encoding="utf-8")
    upload_template(config, aws, (hard_kill_template_key(config), changed))
    return fault_agent.evidence(customer, template)


def owner_tags(config: InstallConfig) -> dict[str, str]:
    """The tags by which the scheduled reaper finds and deletes a stack its run left behind."""
    return {"HonuaGate": "true", "HonuaGateAttempt": f"{config.run_id}-{config.attempt or '1'}"}


def create_install(config: InstallConfig, aws: Any, variant: StackVariant) -> None:
    validate_config(config)
    config.journal_dir.mkdir(parents=True, exist_ok=True)
    journal = Journal(config.journal_dir / "stacks.json")
    publish_bound_template(config, build_disposable_template(config))
    publish_install_template(config, aws)
    if variant is StackVariant.HARD_KILL:
        journal.record("install", faultAgent=publish_hard_kill_template(config, aws))
    request = install_request(config, variant, dict(os.environ))
    require(GATE_STACK_NAME_RE.fullmatch(request.name) is not None, "the stack name is not a gate stack name")
    stack = create(aws, request, lambda **facts: journal.record(
        "install", variant=variant.value, templateUrl=request.template, **facts))
    journal.record("install", url=discover_installation(aws, stack).origin)
    export_stack_url(journal.stacks["install"]["url"])


def export_stack_url(url: str) -> None:
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            stream.write(f"stack_url={url}\n")


def experiments_request(config: InstallConfig, aws: Any, install: dict[str, Any]) -> StackRequest:
    stack = aws("cloudformation", "describe-stacks", "--stack-name", install["id"])["Stacks"][0]
    installation = discover_installation(aws, stack)
    partition, region, account = install["id"].split(":")[1], config.region, config.account
    prefix = f"arn:{partition}:{{service}}:{region}:{account}:"
    alarm = prefix.format(service="cloudwatch") + "alarm:"
    database = installation.resources["Database"]
    parameters = {
        "TargetStackName": install["name"], "TargetStackVariant": StackVariant(install["variant"]).template_value,
        "TargetClusterArn": prefix.format(service="ecs") + f"cluster/{installation.cluster_name}",
        "TargetServiceName": installation.service_name,
        "TargetDatabaseArn": prefix.format(service="rds") + f"db:{database}",
        "TargetDatabaseInstanceIdentifier": database,
        "ServiceHealthAlarmArn": alarm + installation.resources["OpsAlarmNoHealthyTargets"],
        "ServiceErrorAlarmArn": alarm + installation.resources["OpsAlarmTarget5xx"],
        "BudgetNotificationEmail": config.admin_email,
        "PermissionsBoundaryArn": f"arn:{partition}:iam::{account}:policy/HonuaGateFisBoundary",
    }
    template = config.harness_dir / EXPERIMENTS_TEMPLATE
    if StackVariant(install["variant"]) is StackVariant.HARD_KILL:
        template = HARD_KILL_EXPERIMENT
        parameters = {name: value for name, value in parameters.items() if name not in ONLY_OTHER_EXPERIMENTS_TAKE}
    return StackRequest(stack_names(config)["experiments"], template, config.cfn_role_arn, parameters, {
        **owner_tags(config), "honua:chaos-target": "true", "honua:stack-role": "fis-harness",
        "honua:stack-name": install["name"]})


def create_experiments(config: InstallConfig, aws: Any) -> None:
    journal = Journal(config.journal_dir / "stacks.json")
    require("url" in journal.stacks.get("install", {}), "the install was not created")
    create(aws, experiments_request(config, aws, journal.stacks["install"]),
           lambda **facts: journal.record("experiments", **facts))


def stack_problems(aws: Any, stack_id: str) -> list[str]:
    """What CloudFormation did not delete of a stack and its nested stacks; asked by id, because the name is gone."""
    status = aws("cloudformation", "describe-stacks", "--stack-name", stack_id)["Stacks"][0]["StackStatus"]
    problems = [] if status == DELETED else [f"stack {stack_id.split('/')[1]} is {status}"]
    command = ("cloudformation", "list-stack-resources", "--stack-name", stack_id)
    for resource in all_pages(aws, command, "StackResourceSummaries"):
        if resource["ResourceStatus"] != DELETED:
            problems.append(f"{resource['LogicalResourceId']} ({resource['ResourceType']}) is {resource['ResourceStatus']}")
        if resource["ResourceType"] == NESTED_STACK and resource.get("PhysicalResourceId"):
            problems += stack_problems(aws, resource["PhysicalResourceId"])
    return problems


def leftovers(aws: Any, facts: dict[str, Any]) -> list[str]:
    snapshots = retained_snapshots(aws, facts["name"], facts["id"])
    return stack_problems(aws, facts["id"]) + [
        f"snapshot {item['snapshot'] or item.get('note')} remains" for item in snapshots]


def _log_group_pattern_problems(aws: Any, name: str, pattern: str) -> list[str]:
    command = ("logs", "describe-log-groups", "--log-group-name-prefix", pattern.format(name=name))
    problems = []
    for group in all_pages(aws, command, "logGroups"):
        days = group.get("retentionInDays")
        expires = days is not None and days <= CONTAINER_INSIGHTS_RETENTION_DAYS
        if not (pattern == INSIGHTS_LOG_GROUPS and expires):
            problems.append(f"log group {group['logGroupName']} remains with retention {days or 'unlimited'}")
    return problems


def log_group_problems(aws: Any, name: str) -> list[str]:
    """Log groups left behind. ECS makes one for Container Insights outside the stack, and it must expire by itself."""
    facts = {"name": name}
    return [problem for pattern in LOG_GROUPS
            for problem in attempt(facts, lambda pattern=pattern: _log_group_pattern_problems(aws, name, pattern))]


def settled(aws: Any, stack_ref: str) -> dict[str, Any]:
    """The stack once it takes a deletion: a cancelled run may leave an update in flight, which has to end first.
    A stack that is still being created takes one at once."""
    latest: dict[str, Any] = {}

    def is_settled() -> bool:
        try:
            latest.update(aws("cloudformation", "describe-stacks", "--stack-name", stack_ref)["Stacks"][0])
        except RetryableStackRead:
            return False
        status = latest["StackStatus"]
        return status == "CREATE_IN_PROGRESS" or not status.endswith("_IN_PROGRESS")

    Deadline.after(SYSTEM_CLOCK, SETTLE_SECONDS).wait_until(is_settled, (SETTLE_SECONDS, f"{stack_ref} to settle"))
    return latest


def find_stack(aws: Any, facts: dict[str, Any]) -> None:
    """Give a stack without a recorded id the one listed for its name, live or deleted; none was created otherwise."""
    if facts.get("id"):
        return
    named = [stack for stack in listed_gate_stacks(aws) if stack["StackName"] == facts["name"]]
    live = [stack for stack in named if stack["StackStatus"] != DELETED]
    if named:
        facts["id"] = max(live or named, key=lambda stack: str(stack["CreationTime"]))["StackId"]


def attempt(facts: dict[str, Any], step: Callable[[], list[str] | None]) -> list[str]:
    """Run one step for a stack and return its problems, so that a failure does not keep the other stack alive."""
    try:
        return step() or []
    except (ObservationError, TimeoutError, RetryableStackRead, RuntimeError) as error:
        return [f"{facts['name']} was not proven deleted: {error}"]


def owns(config: InstallConfig, stack: dict[str, Any]) -> bool:
    return owner_tags(config).items() <= {tag["Key"]: tag["Value"] for tag in stack.get("Tags") or []}.items()


def cancel_update(config: InstallConfig, aws: Any, stack_ref: str) -> None:
    """Ask for the end of an update in flight, which may otherwise hang for hours; without it, wait as before."""
    try:
        stack = aws("cloudformation", "describe-stacks", "--stack-name", stack_ref)["Stacks"][0]
        if stack["StackStatus"] == "UPDATE_IN_PROGRESS" and owns(config, stack):
            require_disposable_gate_stack(stack)
            aws("cloudformation", "cancel-update-stack", "--stack-name", stack["StackId"])
    except (AwsCommandError, RetryableStackRead) as error:
        print(f"::warning::the update in flight was not cancelled, so teardown waits for it: {redact_value(str(error))}",
              file=sys.stderr)


def request_deletion(config: InstallConfig, aws: Any, facts: dict[str, Any]) -> None:
    """Start deleting a stack, if it is this run's own, without waiting: a cancelled job has minutes left."""
    stack_ref = facts.get("id") or facts["name"]
    cancel_update(config, aws, stack_ref)
    stack = settled(aws, stack_ref)
    own = owns(config, stack)
    require(own or stack["StackStatus"] == DELETED, "it does not belong to this run")
    if stack["StackStatus"] != DELETED:
        require_disposable_gate_stack(stack)
    facts.update(id=stack["StackId"], own=own)
    if stack["StackStatus"] != DELETED:
        turn_off_termination_protection(aws, stack, config.cfn_role_arn)
        aws("cloudformation", "delete-stack", "--stack-name", stack["StackId"])


def confirm_deletion(config: InstallConfig, aws: Any, stack_id: str) -> None:
    """Wait for the deletion, and repeat it once for a stack that needed more than one request."""
    try:
        aws("cloudformation", "wait", "stack-delete-complete", "--stack-name", stack_id)
    except AwsCommandError:
        pass
    stack = settled(aws, stack_id)
    if stack["StackStatus"] != DELETED:
        outcome = delete_stack(aws, stack, config.cfn_role_arn)
        require(outcome["status"] == DELETED, f"it is {outcome['status']}: {outcome.get('failedResources')}")


def tear_down(config: InstallConfig, aws: Any) -> list[str]:
    """Delete what the run created and return everything that is left, in words; an empty list is the proof.

    Both stacks are looked up by the run's own names, so a lost journal cannot hide one. The experiments go
    first, so nothing can start one while the install is deleted.
    """
    recorded = Journal(config.journal_dir / "stacks.json").stacks
    by_role = {role: {**recorded.get(role, {}), "name": name} for role, name in stack_names(config).items()}
    stacks = list(by_role.values())
    problems = []
    for facts in stacks:
        unlisted = attempt(facts, lambda facts=facts: find_stack(aws, facts))
        if unlisted or facts.get("id"):
            problems += attempt(facts, lambda facts=facts: request_deletion(config, aws, facts))
    for facts in (facts for facts in stacks if facts.get("own")):
        problems += attempt(facts, lambda facts=facts: confirm_deletion(config, aws, facts["id"]))
    for facts in (facts for facts in stacks if facts.get("id")):
        problems += attempt(facts, lambda facts=facts: leftovers(aws, facts))
    return problems + attempt(by_role["install"], lambda: log_group_problems(aws, by_role["install"]["name"]))


def collect_evidence(config: InstallConfig, aws: Any, out: Path) -> None:
    """Keep the install's recent log lines and service events; an install that was never created has none."""
    facts = {**Journal(config.journal_dir / "stacks.json").stacks.get("install", {}),
             "name": stack_names(config)["install"]}
    find_stack(aws, facts)
    if facts.get("id"):
        collect(aws, facts["id"], out)


def write_teardown_report(path: Path | None, problems: list[str]) -> None:
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        report = {"nothingLeft": not problems, "left": [redact_value(problem) for problem in problems]}
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def record_refusal(args: argparse.Namespace, call: RefusedCall | None) -> None:
    """Tell an install that AWS refused to the suite from one that the product did not survive."""
    if call is not None and args.evidence_dir is not None:
        args.evidence_dir.mkdir(parents=True, exist_ok=True)
        (args.evidence_dir / REFUSAL_FILE).write_text(json.dumps(redact_value({
            "command": args.command, "runToken": f"{args.run_id}-{args.attempt}",
            "stackName": f"honua-gate-{args.run_id}", "call": call.record})), encoding="utf-8")


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("create-install", "create-experiments", "collect-evidence", "tear-down"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt", default="1")
    parser.add_argument("--image", required=True, help="Digest-pinned server image to install")
    parser.add_argument("--variant", choices=[item.value for item in StackVariant], default=StackVariant.STANDARD.value)
    parser.add_argument("--harness", type=Path, required=True, help="Installer harness checkout")
    parser.add_argument("--journal-dir", type=Path, required=True)
    parser.add_argument("--soak-run", default="", help="create-install: the soak whose other parts may be live beside it")
    parser.add_argument("--report", type=Path, help="tear-down: write what was left behind here")
    parser.add_argument("--evidence-dir", type=Path, help="Write what the install said, or the call AWS refused, here")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    config = InstallConfig(
        run_id=args.run_id, attempt=args.attempt, image=args.image, harness_dir=args.harness,
        journal_dir=args.journal_dir, cfn_role_arn=os.environ.get("HONUA_GATE_CFN_ROLE_ARN", ""),
        admin_email=os.environ.get("HONUA_GATE_ADMIN_EMAIL", ""))
    aws = RecordedAws(AwsCliAdapter(config), SYSTEM_CLOCK)
    try:
        if args.command == "create-install":
            require_no_other_install(aws, args.soak_run)
            create_install(config, aws, StackVariant(args.variant))
        elif args.command == "create-experiments":
            create_experiments(config, aws)
        elif args.command == "collect-evidence":
            require(args.evidence_dir is not None, "collect-evidence needs --evidence-dir")
            collect_evidence(config, aws, args.evidence_dir)
        else:
            problems = tear_down(config, aws)
            write_teardown_report(args.report, problems)
            require(not problems, "left behind: " + "; ".join(problems))
    except (ObservationError, RetryableStackRead, RuntimeError, ValueError, OSError, KeyError) as error:
        print(f"::error::live failure stack {args.command}: {redact_value(str(error))}", file=sys.stderr)
        record_refusal(args, aws.refusal_behind(error))
        return 1
    print(f"live failure stack {args.command}: done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
