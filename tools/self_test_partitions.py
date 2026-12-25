import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import sys

import pytest

PARTITION_COUNT = 6
SELF_TEST_PATHS = (
    "tools/", "e2e/test_licensing.py", "e2e/test_upgrade_chaos.py", "e2e/test_cloud.py",
    "e2e/test_cost_meter.py", "e2e/test_aws_eks.py",
    "e2e/test_large_import.py", "e2e/test_retire_cloud_cell.py", "e2e/test_ga_single_tenant.py",
    "e2e/test_managed_custody.py",
    "e2e/test_update_rollback.py", "e2e/test_cloud_tenant_fixture.py",
    "e2e/dr-drill/test_contract.py", "e2e/test_formats.py",
    "e2e/test_gp_batch_native.py", "e2e/test_deployment_cell.py",
    "e2e/test_historical_candidate.py", "certification/console-read-approve/test_run.py",
)

# These files need a PostgreSQL container. The partitions have none and may skip them; the `database`
# command, run by agent-e2e-contracts.yml, executes the same list and refuses any skip.
DATABASE_TEST_FILES = (
    "tools/hosted_pilot/fixture_import_handoff_test.py",
    "tools/hosted_pilot/fixture_provisioner_postgres_test.py",
    "tools/hosted_pilot/native_bootstrap_postgres_test.py",
    "tools/test_agent_e2e_fixture_database.py",
    "tools/test_agent_e2e_import_cleanup_database.py",
    "tools/test_agent_e2e_import_cleanup_recovery.py",
    "tools/test_agent_e2e_import_database.py",
    "tools/test_agent_e2e_local_sql_live.py",
    "tools/test_agent_e2e_studio_database.py",
    "tools/test_agent_e2e_studio_tenant_database.py",
)

# These need Terraform or user namespaces, which the partitions' runner lacks; the `runner-tools` command,
# run by agent-e2e-contracts.yml with both present, executes the same list and refuses any skip.
RUNNER_TOOL_TESTS = (
    "e2e/test_cloud.py::test_cell_operation_policy_literal_is_accepted_by_terraform_for_the_iac_type",
    "tools/ai_journey_eval/test_isolation_and_campaign.py::test_sandbox_drops_capabilities_before_exec",
)

ALLOWED_SKIPS = (*(f"{file}::" for file in DATABASE_TEST_FILES), *RUNNER_TOOL_TESTS)
UNSKIPPED_RUNS = {"database": DATABASE_TEST_FILES, "runner-tools": RUNNER_TOOL_TESTS}


def is_allowed_skip(nodeid, allowed_skips=ALLOWED_SKIPS):
    return any(
        nodeid == entry or (entry.endswith("::") and nodeid.startswith(entry))
        for entry in allowed_skips
    )


def require_unique_inventory(inventory):
    if not inventory or len(inventory) != len(set(inventory)):
        raise ValueError("self-test inventory must be nonempty and unique")


def partition_inventory(inventory, file_seconds):
    require_unique_inventory(inventory)
    files = defaultdict(list)
    for node in sorted(inventory):
        files[node.split("::", 1)[0]].append(node)
    costs = {file: file_seconds.get(file, 1.0) for file in files}
    if any(type(cost) not in (int, float) or not math.isfinite(cost) or cost <= 0
           for cost in costs.values()):
        raise ValueError("self-test scheduling costs must be positive finite seconds")
    groups = [[] for _ in range(PARTITION_COUNT)]
    loads = [0.0] * PARTITION_COUNT
    for file in sorted(files, key=lambda file: (-costs[file], file)):
        index = min(range(PARTITION_COUNT), key=lambda index: (loads[index], index))
        groups[index].extend(files[file])
        loads[index] += costs[file]
    return [sorted(group) for group in groups]


class ExecutionRecord:
    def __init__(self):
        self.executed = []
        self.skipped = []

    def pytest_runtest_logreport(self, report):
        if report.when == "call" and not hasattr(report, "context"):
            target = self.skipped if report.skipped else self.executed
            target.append(report.nodeid)
        elif report.when == "setup" and report.skipped:
            self.skipped.append(report.nodeid)


class PartitionSelection(ExecutionRecord):
    def __init__(self, partition, file_seconds):
        super().__init__()
        self.partition = partition
        self.file_seconds = file_seconds
        self.inventory = []
        self.selected = []

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        self.inventory = sorted(item.nodeid for item in items)
        self.selected = partition_inventory(self.inventory, self.file_seconds)[self.partition]
        selected = set(self.selected)
        deselected = [item for item in items if item.nodeid not in selected]
        items[:] = [item for item in items if item.nodeid in selected]
        config.hook.pytest_deselected(items=deselected)


def require_complete_execution(selected, executed, skipped=()):
    if not isinstance(skipped, (list, tuple)) or any(not isinstance(node, str) for node in skipped):
        raise ValueError("self-test skipped entries must be a list of strings")
    unexpected = sorted({node for node in skipped if not is_allowed_skip(node)})
    if unexpected:
        raise ValueError(f"unexpected skipped self-tests: {', '.join(unexpected)}")
    overlap = sorted(set(executed) & set(skipped))
    if overlap:
        raise ValueError(f"self-test nodes recorded as both executed and skipped: {', '.join(overlap)}")
    if not selected or Counter(executed) + Counter(skipped) != Counter(selected):
        raise ValueError("self-test partition did not execute its full selection")


def run_pytest(root, arguments, record):
    previous_directory = Path.cwd()
    previous_import_path = list(sys.path)
    try:
        os.chdir(root)
        sys.path.insert(0, str(root))
        return int(pytest.main(arguments, plugins=[record]))
    finally:
        os.chdir(previous_directory)
        sys.path[:] = previous_import_path


def require_every_target_executed(targets, record):
    if record.skipped:
        raise ValueError(f"tests were skipped: {', '.join(sorted(record.skipped))}")
    idle = [target for target in targets
            if not any(node == target or node.startswith(f"{target}::") for node in record.executed)]
    if idle:
        raise ValueError(f"executed nothing: {', '.join(idle)}")


def run_without_skips(root, junit, targets):
    record = ExecutionRecord()
    exit_code = run_pytest(root, [*targets, "-q", f"--junitxml={junit.resolve()}"], record)
    if exit_code == 0:
        try:
            require_every_target_executed(targets, record)
        except ValueError as error:
            print(error, file=sys.stderr)
            exit_code = 1
    return exit_code


def run_partition(root, partition, output):
    if partition not in range(PARTITION_COUNT):
        raise ValueError("invalid self-test partition")
    costs_path = root / ".github/self-test-costs.json"
    costs = json.loads(costs_path.read_text())
    selection = PartitionSelection(partition, costs)
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    exit_code = run_pytest(
        root, [*SELF_TEST_PATHS, "-q", f"--junitxml={output.with_suffix('.xml')}"], selection)
    if exit_code == 0:
        try:
            require_complete_execution(selection.selected, selection.executed, selection.skipped)
        except ValueError as error:
            print(error, file=sys.stderr)
            exit_code = 1
    output.write_text(json.dumps({"partition": partition, "inventory": selection.inventory,
                                  "selected": selection.selected, "executed": sorted(selection.executed),
                                  "skipped": sorted(selection.skipped),
                                  "exitCode": exit_code}, indent=2) + "\n")
    return exit_code


def verify_receipts(receipts):
    if not receipts or any(type(receipt.get("partition")) is not int for receipt in receipts):
        raise ValueError("missing or duplicate self-test partitions")
    indexes = sorted(receipt["partition"] for receipt in receipts)
    if len(receipts) != PARTITION_COUNT or indexes != list(range(PARTITION_COUNT)):
        raise ValueError("missing or duplicate self-test partitions")
    inventory = receipts[0]["inventory"]
    require_unique_inventory(inventory)
    selected = []
    for receipt in receipts:
        exit_code = receipt.get("exitCode")
        if type(exit_code) is not int or exit_code != 0:
            raise ValueError("self-test partition failed")
        if receipt["inventory"] != inventory:
            raise ValueError("self-test collection drift between partitions")
        if "skipped" not in receipt:
            raise ValueError("self-test receipt missing skipped list")
        require_complete_execution(receipt["selected"], receipt["executed"], receipt["skipped"])
        selected.extend(receipt["selected"])
    if Counter(selected) != Counter(inventory):
        raise ValueError("self-test selections must cover the inventory exactly once")


def main():
    parser = argparse.ArgumentParser(description="Run and conserve the six manifest self-test partitions.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("partition", type=int, choices=range(PARTITION_COUNT))
    run.add_argument("--output", type=Path, required=True)
    for name in UNSKIPPED_RUNS:
        commands.add_parser(name).add_argument("--junit", type=Path, required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        return run_partition(Path(__file__).resolve().parents[1], args.partition, args.output)
    if args.command in UNSKIPPED_RUNS:
        return run_without_skips(Path(__file__).resolve().parents[1], args.junit, UNSKIPPED_RUNS[args.command])
    verify_receipts([json.loads(path.read_text()) for path in sorted(args.directory.glob("partition-*.json"))])
    print("All six self-test partitions executed the complete inventory exactly once.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
