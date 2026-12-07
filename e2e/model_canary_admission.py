"""Admit a genuinely signed model canary after a deterministic cloud journey."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from targets.base import ProvisionError
from targets.managed_custody import aws_transcript_signing_key

E2E_DIR = Path(__file__).resolve().parent
JOURNEY_NAME = "journey.json"
MANAGED_TRANSCRIPT_CANARY = "managed-signing-required"
TRANSCRIPT_SIGNER_TARGETS = ("aws-ecs", "aws-serverless")
POSTGRES_CELLS = frozenset(f"{provider}/postgresql" for provider in TRANSCRIPT_SIGNER_TARGETS)


def read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _passing_deterministic_receipt(cell_directory: Path, *, accepts) -> Path | None:
    """The cell journey's passing receipt from this job, which the canary protocol requires."""
    journey = read_json(cell_directory / JOURNEY_NAME) or {}
    records = journey.get("journeyAttempts")
    if not isinstance(records, list):
        return None
    for record in reversed(records):
        if not isinstance(record, dict):
            continue
        path = E2E_DIR / str(record.get("receipt", ""))
        if (path.resolve().parent != cell_directory.resolve()
                or not re.fullmatch(r"receipt-[12]\.json", path.name)):
            continue
        receipt = read_json(path) if path.is_file() else None
        if receipt and accepts(receipt):
            return path
    return None


def signing(state: dict, cell: str) -> tuple[str, list[str]]:
    if cell not in POSTGRES_CELLS:
        raise ProvisionError(f"{cell} is not an approved genuine-model GA cell")
    if state.get("transcriptSigner") != MANAGED_TRANSCRIPT_CANARY:
        raise ProvisionError("the canary requires managed transcript signing")
    signer = aws_transcript_signing_key()
    pin = os.environ.get("TERMINAL_MODEL_SIGNING_MANIFEST_SHA256", "")
    if not signer or not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise ProvisionError("the PostgreSQL canary requires a retained ML-DSA-65 key and protected manifest SHA-256")
    return "full-workflow", ["--managed-signing-key-id", signer["key_id"]]


def _model_canary_target(directory: Path, deterministic: Path, cell: str, endpoint: str) -> tuple[Path, dict]:
    target = deterministic.with_name(deterministic.name.replace("receipt-", "target-"))
    if not target.is_file():
        raise ProvisionError("the passing deterministic journey has no retained target config; the canary is refused")
    config = read_json(target) or {}
    proof = (read_json(deterministic) or {}).get("target")
    if (target.resolve().parent != directory.resolve() or config.get("id") != cell
            or not isinstance(proof, dict) or proof.get("id") != cell
            or proof.get("configSha256") != hashlib.sha256(target.read_bytes()).hexdigest()
            or str(config.get("replicaBaseUrl", "")).rstrip("/") != str(endpoint).rstrip("/")):
        raise ProvisionError("the retained target config is not bound to this deterministic cell and endpoint")
    return target, config


def prerequisite(directory: Path, cell: str, endpoint: str) -> tuple[Path, Path, dict]:
    import terminal_model_canary as canary  # noqa: PLC0415 (tools/ is added to sys.path by the caller)

    journey = canary.load_journey(canary.DEFAULT_JOURNEY)
    deterministic = _passing_deterministic_receipt(
        directory,
        accepts=lambda receipt: canary.is_completed_postgres_receipt(canary.completion(receipt, cell), cell, journey))
    if deterministic is None:
        raise ProvisionError("the cell has no completed PostgreSQL full-workflow receipt with GP proof")
    target, config = _model_canary_target(directory, deterministic, cell, endpoint)
    try:
        canary.validate_deterministic_receipt(
            deterministic, manifest=canary.load_manifest(E2E_DIR.parent / "platform-manifest.yaml"),
            journey=journey, cell=cell, repo_root=E2E_DIR.parent)
    except canary.CanaryError as error:
        raise ProvisionError(str(error)) from error
    return deterministic, target, config
