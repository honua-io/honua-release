"""The snapshot and the restored database of a drill: how they are named, and that the reaper removes them."""
from __future__ import annotations

import pytest

from gate_restored_databases import RESTORES_DATABASE_TAG, drill_suffix, restore_names
import reap_gate_stacks as reaper
from test_reap_gate_stacks import CONFIG, FakeAws, run as sweep_stacks, stack

STACK_NAME = "honua-gate-42-src"
DATABASE = f"{STACK_NAME}-database-1"
ATTEMPT = "42-1"


class DrillAws(FakeAws):
    """A stack whose database a drill restored next to it."""

    def __init__(self):
        super().__init__([stack(STACK_NAME, tags=[
            {"Key": "HonuaGate", "Value": "true"}, {"Key": "HonuaGateAttempt", "Value": ATTEMPT},
            {"Key": RESTORES_DATABASE_TAG, "Value": "true"}])])

    def _list_stack_resources(self, _args):
        return {"StackResourceSummaries": [{"LogicalResourceId": "Database", "ResourceType": "AWS::RDS::DBInstance",
                                            "PhysicalResourceId": DATABASE, "ResourceStatus": "CREATE_COMPLETE"}]}


@pytest.mark.parametrize("sweep", ["the hourly reaper", "a repeated cleanup", "the hourly reaper after the stack"])
def test_the_restored_database_of_a_lost_drill_is_removed_even_after_its_stack(monkeypatch, sweep):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    account = DrillAws()
    deleted_stack, = account.stacks.values()
    if sweep == "the hourly reaper":
        report = sweep_stacks(account)
        assert report.reaped == [{"stack": STACK_NAME, "status": "DELETE_COMPLETE"}]
    else:
        deleted_stack |= {"StackStatus": "DELETE_COMPLETE", "DeletionTime": deleted_stack["CreationTime"]}
        report = (reaper.tear_down(account, (STACK_NAME, ATTEMPT), CONFIG) if sweep == "a repeated cleanup"
                  else sweep_stacks(account))
        assert "delete-stack" not in account.operations()
    assert {"delete-db-instance", "delete-db-snapshot"} <= set(account.operations()) and report.failed == []


def test_a_drill_whose_databases_cannot_be_read_is_reported_and_its_stack_still_deleted(monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    account = DrillAws()
    answers = iter([{"ResponseMetadata": {}}])
    list_resources = account._list_stack_resources
    account._list_stack_resources = lambda args: next(answers, None) or list_resources(args)
    monkeypatch.setattr(account, "_after_deletion", lambda answer, _args: answer)
    report = sweep_stacks(account)
    assert "delete-stack" in account.operations()
    assert any("restored databases could not be looked up" in failure["reason"] for failure in report.failed)


def test_restored_names_keep_their_ending_for_a_long_database_name():
    names = restore_names("honua-gate-" + "a" * 52, STACK_NAME)
    ending = drill_suffix(STACK_NAME)
    assert names.snapshot_id.endswith(f"-snap-{ending}") and names.instance_id.endswith(f"-rst-{ending}")
    assert len(names.snapshot_id) == len(names.instance_id) == 63
