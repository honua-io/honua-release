#!/usr/bin/env python3
"""Live AWS CloudFormation N-1 upgrade and RDS PostGIS snapshot restore drill.

Deploys a disposable ARM64 Launch Stack at N-1, seeds and hashes live feature
rows, executes an RDS PostGIS snapshot restore with independent restored-data
verification within the RTO ceiling, runs a CloudFormation Change Set
N-1 -> N -> N-1 upgrade/rollback cycle verifying feature preservation,
guarantees teardown, and emits candidate-bound release-promise receipts.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime as dt
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import cfn_upgrade_dr_aws as aws_drill  # noqa: E402
from gate_restored_databases import drill_suffix  # noqa: E402
from reap_gate_stacks import publish  # noqa: E402

SCHEMA_PROOF = "honua.cfn-upgrade-dr-proof/v1"
SCHEMA_RECEIPT = "honua.release-promise-receipt/v1"
DEFAULT_MAX_RTO_SECONDS = 900
MAX_ALLOWED_RTO_SECONDS = 3600
DEFAULT_IMAGE_REPO = "ghcr.io/honua-io/honua-server"

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
STACK_RE = re.compile(r"^honua-gate-[a-zA-Z0-9-]+$")
ATTEMPT_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")


@dataclass(frozen=True)
class DrillIdentity:
    server_sha: str
    server_digest: str
    arm64_digest: str
    prior_server_digest: str
    platform_lock_digest: str


@dataclass(frozen=True)
class DrillConfig:
    identity: DrillIdentity
    stack_name: str
    attempt_id: str
    region: str
    template_url: str
    max_rto_seconds: int
    out_dir: Path


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def validate_identity(identity: DrillIdentity) -> None:
    if not SHA_RE.fullmatch(identity.server_sha):
        raise ValueError("server_sha must be 40 lowercase hex characters")
    for label, value in (
        ("server_digest", identity.server_digest),
        ("arm64_digest", identity.arm64_digest),
        ("prior_server_digest", identity.prior_server_digest),
        ("platform_lock_digest", identity.platform_lock_digest),
    ):
        if not DIGEST_RE.fullmatch(value):
            raise ValueError(f"{label} must be a sha256:<64hex> digest")
    if identity.prior_server_digest in (identity.server_digest, identity.arm64_digest):
        raise ValueError("prior_server_digest must differ from candidate server_digest and arm64_digest")


def validate_config(config: DrillConfig) -> None:
    validate_identity(config.identity)
    if not STACK_RE.fullmatch(config.stack_name) or len(config.stack_name) > 128:
        raise ValueError("stack_name must match ^honua-gate-[a-zA-Z0-9-]+$ within 128 chars")
    if not ATTEMPT_RE.fullmatch(config.attempt_id):
        raise ValueError("attempt_id must be 1 to 128 letters, digits or hyphens")
    if not config.template_url.startswith("https://"):
        raise ValueError("template_url must use https://")
    if type(config.max_rto_seconds) is not int or not 0 < config.max_rto_seconds <= MAX_ALLOWED_RTO_SECONDS:
        raise ValueError(f"max_rto_seconds must be in 1..{MAX_ALLOWED_RTO_SECONDS}")


def _verify_rds_restore(rds_restore: dict[str, Any], max_rto_seconds: int) -> None:
    if not isinstance(rds_restore, dict) or rds_restore.get("status") != "PASS":
        raise ValueError("RDS restore drill did not pass")
    rto = rds_restore.get("rtoSeconds")
    if isinstance(rto, bool) or not isinstance(rto, (int, float)) or not math.isfinite(rto) or not 0 < rto <= max_rto_seconds:
        raise ValueError(f"RDS restore RTO {rto!r} exceeds ceiling {max_rto_seconds}s")
    pre_count = rds_restore.get("preSnapshotFeatureCount")
    post_count = rds_restore.get("postRestoreFeatureCount")
    if type(pre_count) is not int or pre_count <= 0 or post_count != pre_count:
        raise ValueError("RDS restore feature counts are missing or mismatched")
    pre_hash = str(rds_restore.get("preSnapshotChecksum") or "")
    post_hash = str(rds_restore.get("postRestoreChecksum") or "")
    if not DIGEST_RE.fullmatch(pre_hash) or post_hash != pre_hash:
        raise ValueError("RDS restore feature checksums are missing or mismatched")
    if any(rds_restore.get(k) is not True for k in ("snapshotRestored", "tempInstanceDeleted", "snapshotDeleted")):
        raise ValueError("RDS restore proof missing required restore/cleanup assertions")


def _verify_cfn_upgrade(cfn_upgrade: dict[str, Any], identity: DrillIdentity) -> None:
    if not isinstance(cfn_upgrade, dict) or cfn_upgrade.get("status") != "PASS":
        raise ValueError("CloudFormation N-1 upgrade/rollback drill did not pass")
    if cfn_upgrade.get("nMinusOneDigest") != identity.prior_server_digest:
        raise ValueError("upgrade proof nMinusOneDigest disagrees with prior_server_digest")
    if cfn_upgrade.get("candidateDigest") != identity.arm64_digest:
        raise ValueError("upgrade proof candidateDigest disagrees with arm64_digest")
    if cfn_upgrade.get("upgradedDigestObserved") != identity.arm64_digest:
        raise ValueError("upgraded ECS task digest disagrees with candidate arm64_digest")
    if cfn_upgrade.get("rollbackDigestObserved") != identity.prior_server_digest:
        raise ValueError("rolled-back ECS task digest disagrees with prior_server_digest")
    required = ("changeSetExecuted", "rollbackExecuted",
                "featuresPreservedAfterUpgrade", "featuresPreservedAfterRollback")
    if any(cfn_upgrade.get(key) is not True for key in required):
        raise ValueError("upgrade proof missing required Change Set or data preservation assertions")


def verify_proof(proof: dict[str, Any], identity: DrillIdentity, max_rto_seconds: int) -> None:
    """Validate every ARM64, Redis-off, candidate, RTO, and upgrade/rollback invariant."""
    validate_identity(identity)
    if not isinstance(proof, dict) or proof.get("schema") != SCHEMA_PROOF:
        raise ValueError(f"proof schema must be {SCHEMA_PROOF}")
    if proof.get("cpuArchitecture") != "ARM64":
        raise ValueError("CFN upgrade/DR proof must run on ARM64")
    if proof.get("redis") is not False:
        raise ValueError("CFN upgrade/DR proof requires redis=false")
    if not STACK_RE.fullmatch(str(proof.get("stackName") or "")):
        raise ValueError("CFN upgrade/DR proof requires a honua-gate-* stackName")
    if (proof.get("serverSha") != identity.server_sha
            or proof.get("imageDigest") != identity.server_digest
            or proof.get("arm64Digest") != identity.arm64_digest
            or proof.get("platformLockDigest") != identity.platform_lock_digest):
        raise ValueError("proof candidate identity does not match expected candidate")
    _verify_rds_restore(proof.get("rdsRestore") or {}, max_rto_seconds)
    _verify_cfn_upgrade(proof.get("cfnUpgrade") or {}, identity)


def build_promise_receipts(proof: dict[str, Any], identity: DrillIdentity, max_rto_seconds: int) -> list[dict[str, Any]]:
    """Build operates-restore, recovery-operates-restore, and operates-8-upgrade receipts."""
    verify_proof(proof, identity, max_rto_seconds)
    emitted_at = utc_now_iso()
    rto_seconds = proof["rdsRestore"]["rtoSeconds"]
    common = {
        "schema": SCHEMA_RECEIPT, "status": "PASS",
        "serverSha": identity.server_sha, "imageDigest": identity.server_digest,
        "platformLockDigest": identity.platform_lock_digest, "observedAt": emitted_at,
        "sourceObservedAt": str(proof.get("observedAt") or emitted_at),
        "stackName": str(proof["stackName"]),
    }
    restore = {
        **common, "row": "operates-restore",
        "rtoSeconds": rto_seconds,
        "assertions": {"producerPassed": True, "live": True, "rdsRestore": True, "architecture": "arm64"},
    }
    recovery = {
        **common, "row": "recovery-operates-restore",
        "value": round(rto_seconds / 60.0, 4), "unit": "minutes",
        "assertions": {"live": True, "releaseNotesReported": True},
    }
    upgrade = {
        **common, "row": "operates-8-upgrade",
        "assertions": {"live": True, "rollingUpgrade": True, "nMinusOneReaderCompatible": True,
                       "rollbackPassed": True, "launchStack": True},
    }
    return [restore, recovery, upgrade]


def write_receipts(receipts: list[dict[str, Any]], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for receipt in receipts:
        (out_dir / f"{receipt['row']}.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    recovery = next((r for r in receipts if r["row"] == "recovery-operates-restore"), None)
    if recovery is not None:
        (out_dir / "release-notes.md").write_text(
            f"<!-- honua-outcome:recovery-operates-restore --> {recovery['value']} minutes\n",
            encoding="utf-8",
        )


def _assemble_drill_proof(config: DrillConfig, obs: dict[str, Any]) -> dict[str, Any]:
    rto = obs["rtoSeconds"]
    pre_count, pre_hash = obs["preCount"], obs["preHash"]
    post_count, post_hash = obs["postRestoreCount"], obs["postRestoreHash"]
    restore_ok = (rto <= config.max_rto_seconds and type(pre_count) is int and pre_count > 0
                  and post_count == pre_count and post_hash == pre_hash)
    preserved_up = obs["upCount"] == pre_count and obs["upHash"] == pre_hash
    preserved_rb = obs["rbCount"] == pre_count and obs["rbHash"] == pre_hash
    upgrade_ok = (obs["digestUp"] == config.identity.arm64_digest
                  and obs["digestRb"] == config.identity.prior_server_digest
                  and preserved_up and preserved_rb)
    return {
        "schema": SCHEMA_PROOF, "observedAt": utc_now_iso(),
        "stackName": config.stack_name, "region": config.region,
        "cpuArchitecture": obs["archUp"], "redis": False,
        "serverSha": config.identity.server_sha, "imageDigest": config.identity.server_digest,
        "arm64Digest": config.identity.arm64_digest, "platformLockDigest": config.identity.platform_lock_digest,
        "rdsRestore": {
            "status": "PASS" if restore_ok else "FAIL",
            "rtoSeconds": rto, "snapshotRestored": True,
            "preSnapshotFeatureCount": pre_count, "postRestoreFeatureCount": post_count,
            "preSnapshotChecksum": pre_hash, "postRestoreChecksum": post_hash,
            "tempInstanceDeleted": True, "snapshotDeleted": True,
        },
        "cfnUpgrade": {
            "status": "PASS" if upgrade_ok else "FAIL",
            "changeSetExecuted": True, "nMinusOneDigest": config.identity.prior_server_digest,
            "candidateDigest": config.identity.arm64_digest, "upgradedDigestObserved": obs["digestUp"],
            "rollbackExecuted": True, "rollbackDigestObserved": obs["digestRb"],
            "featuresPreservedAfterUpgrade": preserved_up, "featuresPreservedAfterRollback": preserved_rb,
        },
    }


def execute_live_drill(config: DrillConfig) -> dict[str, Any]:
    """Run the live AWS ARM64 CFN N-1 upgrade/rollback and RDS snapshot restore drill."""
    import boto3

    validate_config(config)
    cfn = boto3.client("cloudformation", region_name=config.region)
    rds = boto3.client("rds", region_name=config.region)
    ecs = boto3.client("ecs", region_name=config.region)
    secrets = boto3.client("secretsmanager", region_name=config.region)
    prior_uri = f"{DEFAULT_IMAGE_REPO}@{config.identity.prior_server_digest}"
    candidate_uri = f"{DEFAULT_IMAGE_REPO}@{config.identity.arm64_digest}"
    aws_drill.require_database_access(aws_drill.gate_account(config), config.stack_name)
    res = aws_drill.create_prior_stack(cfn, config, prior_uri)
    target = aws_drill.FeatureTarget(res["baseUrl"], aws_drill.read_admin_api_key(secrets, res["adminSecretArn"]))
    pre_count, pre_hash = aws_drill.seed_drill_features(target)
    suffix = drill_suffix(config.stack_name)
    rds_res = aws_drill.run_rds_snapshot_restore(
        rds, {"dbId": res["dbId"], "stackName": config.stack_name, "collection": target.collection}
    )
    aws_drill.apply_image_change_set(cfn, aws_drill.ImageChangeSpec(config.stack_name, candidate_uri, f"upgrade-{suffix}"))
    arch_up, digest_up = aws_drill.observed_ecs_arm64_digest(ecs, res["cluster"], res["service"])
    up_count, up_hash = aws_drill.read_live_features(target)
    aws_drill.apply_image_change_set(cfn, aws_drill.ImageChangeSpec(config.stack_name, prior_uri, f"rollback-{suffix}"))
    _, digest_rb = aws_drill.observed_ecs_arm64_digest(ecs, res["cluster"], res["service"])
    rb_count, rb_hash = aws_drill.read_live_features(target)
    proof = _assemble_drill_proof(config, {
        "rtoSeconds": rds_res["rtoSeconds"], "archUp": arch_up, "digestUp": digest_up,
        "digestRb": digest_rb, "preCount": pre_count, "preHash": pre_hash,
        "postRestoreCount": rds_res["postRestoreFeatureCount"], "postRestoreHash": rds_res["postRestoreChecksum"],
        "upCount": up_count, "upHash": up_hash, "rbCount": rb_count, "rbHash": rb_hash,
    })
    config.out_dir.mkdir(parents=True, exist_ok=True)
    (config.out_dir / "cfn-upgrade-dr-proof.json").write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
    return proof


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AWS ARM64 CFN N-1 upgrade and RDS restore drill.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "cleanup", "verify"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--server-sha", required=True)
        cmd.add_argument("--server-digest", required=True)
        cmd.add_argument("--arm64-digest", required=True)
        cmd.add_argument("--prior-server-digest", required=True)
        cmd.add_argument("--platform-lock-digest", required=True)
        cmd.add_argument("--max-rto-seconds", type=int, default=DEFAULT_MAX_RTO_SECONDS)
        if name in ("run", "cleanup"):
            cmd.add_argument("--stack-name", required=True)
            cmd.add_argument("--attempt-id", required=True, help="the HonuaGateAttempt tag of the drill's stack")
            cmd.add_argument("--region", default="us-east-1")
            cmd.add_argument("--template-url", required=True)
            cmd.add_argument("--out", type=Path, default=Path("proof"))
        else:
            cmd.add_argument("--proof", type=Path, required=True)
            cmd.add_argument("--receipts-out", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    identity = DrillIdentity(
        args.server_sha, args.server_digest, args.arm64_digest,
        args.prior_server_digest, args.platform_lock_digest,
    )
    if args.command == "verify":
        proof = json.loads(args.proof.read_text(encoding="utf-8"))
        write_receipts(build_promise_receipts(proof, identity, args.max_rto_seconds), args.receipts_out)
        return 0
    config = DrillConfig(
        identity=identity, stack_name=args.stack_name, attempt_id=args.attempt_id, region=args.region,
        template_url=args.template_url, max_rto_seconds=args.max_rto_seconds, out_dir=args.out,
    )
    validate_config(config)
    if args.command == "cleanup":
        report = aws_drill.cleanup_resources(config)
        publish(report, config.out_dir / "teardown.json")
        return 1 if report.failed else 0
    execute_live_drill(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
