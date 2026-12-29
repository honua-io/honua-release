#!/usr/bin/env python3
"""Fail-closed verifier for an upgrade drill: earlier release to candidate and back, on one Launch Stack install."""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from cfn_drill_proof import (
    DIGEST_RE,
    SHA_RE,
    Candidate,
    arm64_digest,
    installer_commit,
    receipt,
    require,
    require_true,
    run_verifier,
    section,
    server_component,
    verifier_parser,
    verify_drill,
)

SCHEMA_UPGRADE_PROOF = "honua.cfn-upgrade-proof/v1"
UPGRADE_ROW = "operates-8-upgrade"
MIN_READS = 20
UPGRADE_CHECKS = ("changeSetExecuted", "rollbackExecuted", "featuresPreservedAfterUpgrade",
                  "featuresPreservedAfterRollback")


@dataclass(frozen=True)
class UpgradePath:
    """What the two releases' own manifests name, never what the proof says."""

    prior_digest: str
    prior_installer: str
    candidate_installer: str


def verify_reads(upgrade: dict[str, Any], name: str) -> None:
    """The features answered every read made while the tasks were being replaced."""
    reads = section(upgrade, name)
    total, failed = reads.get("total"), reads.get("failed")
    require(type(total) is int and total >= MIN_READS, f"{name}.total: fewer than {MIN_READS} reads")
    require(type(failed) is int and failed == 0, f"{name}.failed: {failed!r} reads were not answered")


def verify_templates(upgrade: dict[str, Any], path: UpgradePath) -> None:
    """The stack moved from the earlier release's template to the candidate's and back."""
    for name, commit in (("nMinusOneInstallerSha", path.prior_installer), ("candidateInstallerSha", path.candidate_installer)):
        require(SHA_RE.fullmatch(commit) and upgrade.get(name) == commit,
                f"cfnUpgrade.{name}: disagrees with the release it names")
    prior, upgraded, reverted = (str(upgrade.get(name)) for name in (
        "nMinusOneTemplateSha256", "upgradedTemplateSha256Observed", "rollbackTemplateSha256Observed"))
    require(all(DIGEST_RE.fullmatch(digest) for digest in (prior, upgraded)), "cfnUpgrade: a template version is missing")
    require(upgraded != prior, "cfnUpgrade.upgradedTemplateSha256Observed: the stack still runs the earlier template")
    require(reverted == prior, "cfnUpgrade.rollbackTemplateSha256Observed: the stack did not return to the earlier template")


def verify_upgrade_proof(proof: Any, candidate: Candidate, path: UpgradePath) -> None:
    prior_digest = path.prior_digest
    require(DIGEST_RE.fullmatch(prior_digest), "the earlier release names no linux/arm64 server digest")
    require(prior_digest not in (candidate.server_digest, candidate.arm64_digest),
            "the earlier release must differ from the candidate")
    verify_drill(proof, candidate, SCHEMA_UPGRADE_PROOF)
    upgrade = section(proof, "cfnUpgrade")
    expected = {"nMinusOneDigest": prior_digest, "candidateDigest": candidate.arm64_digest,
                "upgradedDigestObserved": candidate.arm64_digest, "rollbackDigestObserved": prior_digest}
    for name, digest in expected.items():
        require(upgrade.get(name) == digest, f"cfnUpgrade.{name}: disagrees with the release it names")
    verify_templates(upgrade, path)
    require_true(upgrade, UPGRADE_CHECKS, "cfnUpgrade")
    for name in ("readsDuringUpgrade", "readsDuringRollback"):
        verify_reads(upgrade, name)


def build_upgrade_receipts(proof: Any, candidate: Candidate, path: UpgradePath) -> list[dict[str, Any]]:
    """After the rollback the earlier image serves the schema the candidate migrated, which makes it a compatible reader."""
    verify_upgrade_proof(proof, candidate, path)
    return [{**receipt(proof, candidate, UPGRADE_ROW),
             "assertions": {"live": True, "rollingUpgrade": True, "nMinusOneReaderCompatible": True,
                            "rollbackPassed": True, "launchStack": True}}]


def main(argv: list[str] | None = None) -> int:
    parser = verifier_parser(__doc__)
    parser.add_argument("--prior-manifest", type=Path, required=True, help="The earlier release's platform manifest")
    args = parser.parse_args(argv)
    path = UpgradePath(arm64_digest(server_component(args.prior_manifest)), installer_commit(args.prior_manifest),
                       installer_commit(args.manifest))
    return run_verifier(args, partial(build_upgrade_receipts, path=path))


if __name__ == "__main__":
    raise SystemExit(main())
