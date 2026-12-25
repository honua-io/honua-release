"""Every field of a drill's proof follows what the drill recorded, and a step that did not report leaves no receipt."""
from __future__ import annotations

import copy
from dataclasses import replace

import pytest

from booted_restore_proof import build_booted_receipts
from cfn_drill_proof import ProofError
import cfn_drill_runs
from cfn_drill_runs import restore_proof, upgrade_proof
from cfn_upgrade_proof import build_upgrade_receipts
from report_fields import fields, moved_fields
from test_cfn_drill_runs import (  # noqa: F401 - account and make_drill are fixtures
    CANDIDATE, PRIOR, account, delete_everything, make_drill, restore, upgrade, upgrade_path, verify,
)

SAME_DATA = {"serverBoot.restoredDbConnected", "serverBoot.readSmokePassed"}
GONE = {"cleanup.left", "rdsRestore.tempInstanceDeleted", "rdsRestore.snapshotDeleted"}
LEFT = ["Files is still there"]
RESTORE_FACTS = [
    ("source", "redis", True, {"redis"}),
    ("restored", "redis", None, {"redis"}),
    ("baseline", "count", 4, SAME_DATA | {"rdsRestore.preSnapshotFeatureCount"}),
    ("baseline", "digest", "other", SAME_DATA | {"rdsRestore.preSnapshotChecksum"}),
    ("baseline", "attachment", "other",
     {"serverBoot.objectStorageChecksumBefore", "serverBoot.restoredObjectStorageConnected"}),
    ("recovery", "databaseSeconds", 601, {"rdsRestore.rtoSeconds"}),
    ("recovery", "restoredInstance", "other", {"rdsRestore.restoredInstanceId"}),
    ("recovery", "fromSnapshot", False, {"rdsRestore.snapshotRestored"}),
    ("steps", "filesCopied", 0, {"serverBoot.filesCopied"}),
    ("steps", "credentialsInvalidated", False,
     {"serverBoot.priorCredentialsInvalidated", "serverBoot.priorSessionsInvalidated"}),
    ("verified", "readiness", 503, {"serverBoot.readinessHttpStatus"}),
    ("verified", "count", 2, SAME_DATA | {"rdsRestore.postRestoreFeatureCount"}),
    ("verified", "digest", "other", SAME_DATA | {"rdsRestore.postRestoreChecksum"}),
    ("verified", "attachment", "other",
     {"serverBoot.objectStorageChecksumAfter", "serverBoot.restoredObjectStorageConnected"}),
    ("verified", "written", False, {"serverBoot.writeSmokePassed"}),
    ("verified", "sessionRefused", False, {"serverBoot.priorSessionsInvalidated"}),
    ("verified", "keyRefused", False, {"serverBoot.priorCredentialsInvalidated"}),
    ("verified", "image", "other", {"serverBoot.runningDigestObserved"}),
    ("verified", "architecture", "X86_64", {"cpuArchitecture"}),
    ("verified", "database", "other", {"serverBoot.bootedAgainstRestoredInstanceId"}),
    ("verified", "recoverySeconds", 1, {"rdsRestore.serviceRecoverySeconds"}),
    ("teardown-steps", "left", LEFT, GONE),
    ("teardown-restored", "left", LEFT, GONE),
    ("teardown-source", "left", LEFT, GONE),
]
UPGRADE_FACTS = [
    ("source", "installerSha", "other", {"cfnUpgrade.nMinusOneInstallerSha"}),
    ("source", "redis", True, {"redis"}),
    ("baseline", "image", "other", {"cfnUpgrade.nMinusOneDigest"}),
    ("baseline", "architecture", "X86_64", {"cpuArchitecture"}),
    ("baseline", "template", "other", {"cfnUpgrade.nMinusOneTemplateSha256"}),
    ("upgrade", "installerSha", "other", {"cfnUpgrade.candidateInstallerSha"}),
    ("upgrade", "image", "other", {"cfnUpgrade.upgradedDigestObserved"}),
    ("upgrade", "architecture", "X86_64", {"cpuArchitecture"}),
    ("upgrade", "total", 1, {"cfnUpgrade.readsDuringUpgrade.total"}),
    ("upgrade", "failed", 1, {"cfnUpgrade.readsDuringUpgrade.failed"}),
    ("upgrade", "template", "other", {"cfnUpgrade.upgradedTemplateSha256Observed"}),
    ("upgrade", "preserved", False, {"cfnUpgrade.featuresPreservedAfterUpgrade"}),
    ("rollback", "image", "other", {"cfnUpgrade.rollbackDigestObserved"}),
    ("rollback", "architecture", "X86_64", {"cpuArchitecture"}),
    ("rollback", "total", 1, {"cfnUpgrade.readsDuringRollback.total"}),
    ("rollback", "failed", 1, {"cfnUpgrade.readsDuringRollback.failed"}),
    ("rollback", "template", "other", {"cfnUpgrade.rollbackTemplateSha256Observed"}),
    ("rollback", "preserved", False, {"cfnUpgrade.featuresPreservedAfterRollback"}),
    ("teardown-steps", "left", LEFT, {"cleanup.left"}),
    ("teardown-restored", "left", LEFT, {"cleanup.left"}),
    ("teardown-source", "left", LEFT, {"cleanup.left"}),
]
CANDIDATE_FACTS = {"server_sha": "serverSha", "server_digest": "imageDigest", "arm64_digest": "arm64Digest",
                   "platform_lock_digest": "platformLockDigest"}
UPGRADED_DIGEST = "cfnUpgrade.candidateDigest"
# These state that a step was reached. The tests that drop a step's record prove them.
REACHED = {"status", "cleanup.alwaysRan", "rdsRestore.status", "serverBoot.status", "cfnUpgrade.changeSetExecuted",
           "cfnUpgrade.rollbackExecuted"}
RUN_SETTINGS = {"region": ("eu-west-1", "eu-west-1"), "run_id": ("43", "honua-gate-43-src")}
RUN_FIELDS = {"region": "region", "run_id": "stackName"}


@pytest.fixture
def restored(make_drill):  # noqa: F811
    drill = make_drill()
    restore(drill)
    verify(drill)
    delete_everything(drill)
    return drill


@pytest.fixture
def upgraded(make_drill):  # noqa: F811
    drill = make_drill(PRIOR)
    upgrade(drill)
    delete_everything(drill)
    return drill


def fields_that_follow(drill, build, change):
    role, fact, value = change
    before = build(drill, CANDIDATE)
    drill.journal.stacks = copy.deepcopy(drill.journal.stacks)
    assert drill.journal.stacks[role][fact] != value
    drill.journal.stacks[role][fact] = value
    return moved_fields(before, build(drill, CANDIDATE)) - {"observedAt"}


@pytest.mark.parametrize(("role", "fact", "value", "expected"), RESTORE_FACTS)
def test_the_restore_proof_follows_each_recorded_fact(restored, role, fact, value, expected):
    assert fields_that_follow(restored, restore_proof, (role, fact, value)) == expected


@pytest.mark.parametrize(("role", "fact", "value", "expected"), UPGRADE_FACTS)
def test_the_upgrade_proof_follows_each_recorded_fact(upgraded, role, fact, value, expected):
    assert fields_that_follow(upgraded, upgrade_proof, (role, fact, value)) == expected


def fields_that_follow_the_candidate(drill, build, name):
    other = replace(CANDIDATE, **{name: "9" * 40 if name == "server_sha" else "sha256:" + "9" * 64})
    return moved_fields(build(drill, CANDIDATE), build(drill, other)) - {"observedAt"}


@pytest.mark.parametrize(("name", "field"), CANDIDATE_FACTS.items())
def test_the_restore_proof_follows_each_fact_of_the_candidate(restored, name, field):
    assert fields_that_follow_the_candidate(restored, restore_proof, name) == {field}


@pytest.mark.parametrize(("name", "field"), CANDIDATE_FACTS.items())
def test_the_upgrade_proof_follows_each_fact_of_the_candidate(upgraded, name, field):
    upgraded_to = {UPGRADED_DIGEST} if name == "arm64_digest" else set()
    assert fields_that_follow_the_candidate(upgraded, upgrade_proof, name) == {field} | upgraded_to


DRILLS = [("restored", restore_proof), ("upgraded", upgrade_proof)]


@pytest.mark.parametrize("setting", RUN_SETTINGS)
@pytest.mark.parametrize(("drill", "build"), DRILLS)
def test_the_proof_names_the_region_and_the_stack_of_the_run(request, drill, build, setting):
    ran = request.getfixturevalue(drill)
    value, named = RUN_SETTINGS[setting]
    after = build(replace(ran, config=replace(ran.config, **{setting: value})), CANDIDATE)
    field = RUN_FIELDS[setting]
    assert moved_fields(build(ran, CANDIDATE), after) - {"observedAt"} == {field} and after[field] == named


@pytest.mark.parametrize(("drill", "build"), DRILLS)
def test_the_proof_gives_the_time_it_was_made(request, monkeypatch, drill, build):
    monkeypatch.setattr(cfn_drill_runs, "utc_now_iso", lambda: "2027-01-05T00:00:00Z")
    assert build(request.getfixturevalue(drill), CANDIDATE)["observedAt"] == "2027-01-05T00:00:00Z"


@pytest.mark.parametrize(("drill", "build", "facts"), [
    ("restored", restore_proof, RESTORE_FACTS), ("upgraded", upgrade_proof, UPGRADE_FACTS)])
def test_no_proof_field_is_without_a_test_that_moves_it(request, drill, build, facts):
    proof = fields(build(request.getfixturevalue(drill), CANDIDATE))
    moved = set().union(*(expected for *_, expected in facts), CANDIDATE_FACTS.values(), RUN_FIELDS.values(), {UPGRADED_DIGEST, "observedAt"})
    # The verifiers refuse any other schema.
    assert proof.keys() - moved - REACHED == {"schema"}


@pytest.mark.parametrize("step", ["baseline", "recovery", "steps", "verified",
                                  "teardown-steps", "teardown-restored", "teardown-source"])
def test_a_restore_step_that_did_not_report_leaves_no_receipt(restored, step):
    del restored.journal.stacks[step]
    with pytest.raises((KeyError, ProofError)):
        build_booted_receipts(restore_proof(restored, CANDIDATE), CANDIDATE)


@pytest.mark.parametrize("step", ["source", "baseline", "upgrade", "rollback",
                                  "teardown-steps", "teardown-restored", "teardown-source"])
def test_an_upgrade_step_that_did_not_report_leaves_no_receipt(upgraded, step):
    path = upgrade_path(upgraded)
    del upgraded.journal.stacks[step]
    with pytest.raises((KeyError, ProofError)):
        build_upgrade_receipts(upgrade_proof(upgraded, CANDIDATE), CANDIDATE, path)
