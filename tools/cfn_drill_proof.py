"""What the restore and upgrade drill proofs share: the candidate they bind, the checks, and the receipts."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import datetime as dt
import json
from pathlib import Path
import re
import sys
from typing import Any

import yaml

SCHEMA_RECEIPT = "honua.release-promise-receipt/v1"
RECOVERY_ROW = "recovery-operates-restore"
SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
STACK_RE = re.compile(r"honua-gate-[a-zA-Z0-9-]+")


class ProofError(ValueError):
    """The proof is incomplete, failed, or belongs to another candidate."""


@dataclass(frozen=True)
class Candidate:
    server_sha: str
    server_digest: str
    arm64_digest: str
    platform_lock_digest: str

    def __post_init__(self) -> None:
        require(SHA_RE.fullmatch(self.server_sha), "server_sha must be 40 lowercase hex characters")
        for name in ("server_digest", "arm64_digest", "platform_lock_digest"):
            require(DIGEST_RE.fullmatch(getattr(self, name)), f"{name} must be a sha256:<64hex> digest")

    def facts(self) -> dict[str, str]:
        return {"serverSha": self.server_sha, "imageDigest": self.server_digest,
                "arm64Digest": self.arm64_digest, "platformLockDigest": self.platform_lock_digest}


def require(condition: Any, message: str) -> None:
    if not condition:
        raise ProofError(message)


def server_component(manifest: Path) -> dict[str, Any]:
    return yaml.safe_load(manifest.read_text(encoding="utf-8"))["components"]["honua-server"]


def arm64_digest(server: dict[str, Any]) -> str:
    return str((server.get("platformDigests") or {}).get("arm64") or "")


def installer_commit(manifest: Path) -> str:
    installer = yaml.safe_load(manifest.read_text(encoding="utf-8")).get("installer") or {}
    return str(installer.get("sha") or "")


def candidate_from_manifest(manifest: Path, platform_lock_digest: str) -> Candidate:
    server = server_component(manifest)
    return Candidate(str(server["sha"]), str(server["digest"]), arm64_digest(server), platform_lock_digest)


def section(document: dict[str, Any], name: str) -> dict[str, Any]:
    value = document.get(name)
    require(isinstance(value, dict), f"{name}: expected object")
    return value


def require_true(document: dict[str, Any], names: tuple[str, ...], path: str) -> None:
    for name in names:
        require(document.get(name) is True, f"{path}.{name}: must be true")


def verify_drill(proof: Any, candidate: Candidate, schema: str) -> None:
    """The checks every drill proof must pass, whatever it drilled."""
    require(isinstance(proof, dict) and proof.get("schema") == schema, f"proof.schema: expected {schema}")
    require(proof.get("status") == "PASS", "proof.status: the drill did not complete with PASS status")
    require(proof.get("cpuArchitecture") == "ARM64", "proof.cpuArchitecture: expected ARM64")
    require(proof.get("redis") is False, "proof.redis: expected false")
    require(STACK_RE.fullmatch(str(proof.get("stackName") or "")), "proof.stackName: expected a honua-gate-* stack")
    require(candidate.facts().items() <= proof.items(), "proof: candidate identity mismatch")
    cleanup = section(proof, "cleanup")
    require_true(cleanup, ("alwaysRan",), "cleanup")
    require(cleanup.get("left") == [], "cleanup.left: the drill left resources behind")


def receipt(proof: dict[str, Any], candidate: Candidate, row: str) -> dict[str, Any]:
    emitted_at = utc_now_iso()
    bound = {name: value for name, value in candidate.facts().items() if name != "arm64Digest"}
    return {"schema": SCHEMA_RECEIPT, "status": "PASS", "row": row, **bound, "observedAt": emitted_at,
            "sourceObservedAt": str(proof.get("observedAt") or emitted_at), "stackName": str(proof["stackName"])}


def write_receipts(receipts: list[dict[str, Any]], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for item in receipts:
        (out_dir / f"{item['row']}.json").write_text(json.dumps(item, indent=2) + "\n", encoding="utf-8")
        if item["row"] == RECOVERY_ROW:
            (out_dir / "release-notes.md").write_text(
                f"<!-- honua-outcome:{RECOVERY_ROW} --> {item['value']} minutes\n", encoding="utf-8")


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def verifier_parser(description: str | None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--manifest", type=Path, required=True, help="The candidate's platform manifest")
    parser.add_argument("--platform-lock-digest", required=True)
    parser.add_argument("--proof", type=Path, required=True)
    parser.add_argument("--receipts-out", type=Path, required=True)
    return parser


def run_verifier(args: argparse.Namespace, build: Callable[[Any, Candidate], list[dict[str, Any]]]) -> int:
    """Write the receipts the proof supports, or none and exit 1."""
    try:
        candidate = candidate_from_manifest(args.manifest, args.platform_lock_digest)
        write_receipts(build(json.loads(args.proof.read_text(encoding="utf-8")), candidate), args.receipts_out)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"::error::drill proof rejected: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0
