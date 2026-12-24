"""The two drills, one step per function, and the proof each builds from what its steps recorded."""
from __future__ import annotations

from dataclasses import asdict
from functools import partial
from typing import Any

from booted_restore_proof import SCHEMA_BOOTED_PROOF
from cfn_drill_proof import Candidate, utc_now_iso
from cfn_drill_stacks import (
    Drill,
    StackUpdate,
    candidate_release,
    carried_parameters,
    checked_out_commit,
    publish_release_template,
    running_server,
    running_template,
    updated_parameters,
)
from cfn_upgrade_proof import SCHEMA_UPGRADE_PROOF
from drill_service import (
    DrillLayer,
    create_layer,
    key_is_accepted,
    read_attachment,
    read_live_features,
    revoke_key,
    session_is_accepted,
    wait_ready,
    write_and_read_back,
)
from gate_restored_databases import drill_suffix
from gate_stack_evidence import redacted_text
from launch_stack_aws import STACK_CAPABILITIES
from launch_stack_observations import require
from live_failure_suite.gate_stack import as_utc
from live_failure_suite.service_api import ServiceApi, ServiceError
from live_failure_suite.waiting import Clock
from runs_itself_install import InstallConfig

CHANGE_SET_LIMIT_SECONDS = 300


def seed(drill: Drill, api: ServiceApi) -> None:
    """Put data and a file into the source install and record what every later read must match."""
    wait_ready(api, drill.clock)
    layer = create_layer(api, drill.clock)
    count, digest = read_live_features(api, layer)
    image, architecture = running_server(drill, "source")
    drill.journal.record("baseline", layer=asdict(layer), count=count, digest=digest, image=image,
                         architecture=architecture, attachment=read_attachment(api, layer),
                         template=running_template(drill, "source"))


def drilled_layer(drill: Drill) -> DrillLayer:
    return DrillLayer(**drill.facts("baseline")["layer"])


def require_live_credentials(api: ServiceApi, session: str) -> None:
    """The credentials the restored server must refuse have to work on the source, or their refusal proves nothing."""
    require(key_is_accepted(api), "the source install does not accept the operator's key")
    require(session_is_accepted(api, session), "the source install does not accept the operator's session")


def verify_restored(drill: Drill, api: ServiceApi, old: tuple[str, str, str]) -> None:
    """Compare the restored service with the baseline and try the credentials the snapshot carried."""
    old_key, old_key_id, old_session = old
    ready = wait_ready(api, drill.clock)
    layer = drilled_layer(drill)
    count, digest = read_live_features(api, layer)
    answered_at = drill.clock.moment().utc
    revoke_key(api, old_key_id)
    image, architecture = running_server(drill, "restored")
    drill.journal.record(
        "verified", readiness=ready, count=count, digest=digest, attachment=read_attachment(api, layer),
        written=write_and_read_back(api, layer), sessionRefused=not session_is_accepted(api, old_session),
        keyRefused=not key_is_accepted(api.with_key(old_key)), image=image, architecture=architecture,
        database=drill.resources("restored")["Database"],
        recoverySeconds=(as_utc(answered_at) - as_utc(drill.facts("recovery")["requestedAt"])).total_seconds())


class ReadCounter:
    """Reads the drilled features again and again while the tasks are replaced, and counts the reads that failed."""

    def __init__(self, api: ServiceApi, layer: DrillLayer) -> None:
        self._api, self._layer = api, layer
        self.total = self.failed = 0

    def read(self) -> None:
        self.total += 1
        try:
            read_live_features(self._api, self._layer)
        except ServiceError:
            self.failed += 1


def upgrade_to_candidate(drill: Drill, api: ServiceApi) -> None:
    release = candidate_release(drill.config)
    publish_release_template(release)
    drill.journal.record("upgrade", installerSha=checked_out_commit(release))
    move_to_release(drill, api, ("upgrade", release))


def return_to_earlier_release(drill: Drill, api: ServiceApi) -> None:
    move_to_release(drill, api, ("rollback", drill.config))


def move_to_release(drill: Drill, api: ServiceApi, step: tuple[str, InstallConfig]) -> None:
    """Move the source install to a release's template and image through a change set, as an operator does."""
    name, release = step
    update = StackUpdate(drill, "source")
    change_set = f"{name}-{drill_suffix(drill.name('source'))}"
    target = ("--stack-name", update.before["StackId"], "--change-set-name", change_set)
    drill.aws("cloudformation", "create-change-set", *target, "--template-url", release.template_url,
              "--role-arn", drill.config.cfn_role_arn, "--capabilities", *STACK_CAPABILITIES,
              "--parameters", updated_parameters(carried_parameters(drill, update.before, release.template_url),
                                                 {"ServerImageUri": release.image}))
    drill.wait(partial(change_set_is_ready, drill, target), (CHANGE_SET_LIMIT_SECONDS, f"the {name} change set"))
    reads = ReadCounter(api, drilled_layer(drill))
    drill.aws("cloudformation", "execute-change-set", *target)
    update.follow(reads.read)
    digest, architecture = running_server(drill, "source")
    count, features = read_live_features(api, drilled_layer(drill))
    baseline = drill.facts("baseline")
    drill.journal.record(name, image=digest, architecture=architecture, total=reads.total, failed=reads.failed,
                         template=running_template(drill, "source"),
                         preserved=(count, features) == (baseline["count"], baseline["digest"]))


def change_set_is_ready(drill: Drill, target: tuple[str, ...]) -> bool:
    answer = drill.aws("cloudformation", "describe-change-set", *target)
    require(answer["Status"] != "FAILED",
            f"CloudFormation refused the change set: {redacted_text(answer.get('StatusReason', 'no reason given'))}")
    return answer["Status"] == "CREATE_COMPLETE"


def teardown_facts(drill: Drill) -> dict[str, Any]:
    """Every teardown step must have reported; a step that never ran leaves its part unproven."""
    reports = [drill.facts(f"teardown-{part}") for part in drill.names]
    left = [problem for report in reports for problem in report.get("left", ["a teardown step did not report"])]
    return {"alwaysRan": all("left" in report for report in reports), "left": left}


def _proof(drill: Drill, candidate: Candidate, measured: dict[str, Any]) -> dict[str, Any]:
    installs = [drill.facts(role) for role in ("source", "restored") if drill.facts(role)]
    return {"status": "PASS", "observedAt": utc_now_iso(), "stackName": drill.name("source"),
            "region": drill.config.region, "redis": any(facts.get("redis") is not False for facts in installs),
            **candidate.facts(), "cleanup": teardown_facts(drill), **measured}


def restore_proof(drill: Drill, candidate: Candidate) -> dict[str, Any]:
    baseline, recovery, verified = (drill.facts(name) for name in ("baseline", "recovery", "verified"))
    steps = drill.facts("steps")
    gone = teardown_facts(drill) == {"alwaysRan": True, "left": []}
    same_data = (verified["count"], verified["digest"]) == (baseline["count"], baseline["digest"])
    return _proof(drill, candidate, {
        "schema": SCHEMA_BOOTED_PROOF, "cpuArchitecture": verified["architecture"],
        "rdsRestore": {
            "status": "PASS", "rtoSeconds": recovery["databaseSeconds"],
            "serviceRecoverySeconds": verified["recoverySeconds"],
            "restoredInstanceId": recovery["restoredInstance"], "snapshotRestored": recovery["fromSnapshot"],
            "preSnapshotFeatureCount": baseline["count"], "postRestoreFeatureCount": verified["count"],
            "preSnapshotChecksum": baseline["digest"], "postRestoreChecksum": verified["digest"],
            "tempInstanceDeleted": gone, "snapshotDeleted": gone},
        "serverBoot": {
            "status": "PASS", "bootedAgainstRestoredInstanceId": verified["database"],
            "runningDigestObserved": verified["image"], "readinessHttpStatus": verified["readiness"],
            "restoredDbConnected": same_data, "readSmokePassed": same_data, "writeSmokePassed": verified["written"],
            "restoredObjectStorageConnected": verified["attachment"] == baseline["attachment"],
            "objectStorageChecksumBefore": baseline["attachment"], "objectStorageChecksumAfter": verified["attachment"],
            "filesCopied": steps["filesCopied"],
            # A session can also be refused because it expired, so the count of deleted ones has to agree.
            "priorCredentialsInvalidated": verified["keyRefused"] and steps["credentialsInvalidated"],
            "priorSessionsInvalidated": verified["sessionRefused"] and steps["credentialsInvalidated"]}})


def upgrade_proof(drill: Drill, candidate: Candidate) -> dict[str, Any]:
    prior, upgraded, reverted = (drill.facts(name) for name in ("baseline", "upgrade", "rollback"))
    architectures = {step["architecture"] for step in (prior, upgraded, reverted)}
    return _proof(drill, candidate, {
        "schema": SCHEMA_UPGRADE_PROOF, "cpuArchitecture": "/".join(sorted(architectures)),
        "cfnUpgrade": {
            "nMinusOneInstallerSha": drill.facts("source")["installerSha"], "candidateInstallerSha": upgraded["installerSha"],
            "nMinusOneTemplateSha256": prior["template"], "upgradedTemplateSha256Observed": upgraded["template"],
            "rollbackTemplateSha256Observed": reverted["template"],
            "changeSetExecuted": True, "nMinusOneDigest": prior["image"], "candidateDigest": candidate.arm64_digest,
            "upgradedDigestObserved": upgraded["image"], "featuresPreservedAfterUpgrade": upgraded["preserved"],
            "readsDuringUpgrade": {"total": upgraded["total"], "failed": upgraded["failed"]},
            "rollbackExecuted": True, "rollbackDigestObserved": reverted["image"],
            "featuresPreservedAfterRollback": reverted["preserved"],
            "readsDuringRollback": {"total": reverted["total"], "failed": reverted["failed"]}}})
