#!/usr/bin/env python3
"""Join post-candidate evidence and fail closed on identity drift."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple


SHA = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
IDENTITY_KEYS = {"image_digest", "imageDigest", "serverImage", "server_image", "image"}
SOURCE_KEYS = {"source_sha", "sourceSha", "serverRevision", "server_revision"}
TIME_KEYS = {"generatedAt", "generated_at", "generated_at_utc"}


class CandidateIdentity(NamedTuple):
    digest: str
    source_sha: str


class PythonCertification(NamedTuple):
    wheel: dict[str, str]
    requirements_revision: str


class VerdictForm(NamedTuple):
    marker: dict[str, str]
    errors: Callable[[dict[str, Any]], list[str]]


def values_at(value: Any, names: set[str], path: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else key
            if key in names:
                yield child_path, child
            yield from values_at(child, names, child_path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from values_at(child, names, f"{path}[{index}]")


def parse_time(value: Any, label: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{label} is missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} is not RFC3339") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} has no timezone")
    return parsed.astimezone(timezone.utc)


def _extract_digest(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if DIGEST.fullmatch(value):
        return value
    match = re.search(r"sha256:[0-9a-f]{64}", value)
    return match.group(0) if match else None


def _check_identities(receipt: Any, digest: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    identities = list(values_at(receipt, IDENTITY_KEYS))
    matching = [path for path, value in identities if _extract_digest(value) == digest]
    conflicting = [path for path, value in identities if _extract_digest(value) != digest]
    if not matching:
        errors.append(f"receipt does not name candidate digest {digest}")
    if conflicting:
        errors.append(f"receipt contains a conflicting digest at {', '.join(conflicting)}")
    return matching, errors


def _protocol_certificate_errors(certificate: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    scope = certificate.get("operation_scope")
    if not isinstance(scope, dict) or scope.get("complete") is not True:
        errors.append("receipt operation_scope.complete is not true")
    observations = certificate.get("observations")
    if not isinstance(observations, list) or not observations:
        errors.append("receipt has no observations")
        return errors
    not_passed = sum(not matches_fields(observation, {"result": "pass"}) for observation in observations)
    if not_passed:
        errors.append(f"receipt: {not_passed} of {len(observations)} observations are not pass")
    return errors


def _realtime_evidence_errors(evidence: dict[str, Any]) -> list[str]:
    summary = evidence.get("summary")
    status = summary.get("status") if isinstance(summary, dict) else None
    if status != "executed":
        return [f"receipt summary.status is not executed: {status!r}"]
    errors: list[str] = []
    executed = summary.get("executed")
    if type(executed) is not int or executed <= 0:
        errors.append(f"receipt summary.executed must be a positive integer: {executed!r}")
    failed = summary.get("failed")
    if type(failed) is not int or failed != 0:
        errors.append(f"receipt summary.failed must be 0: {failed!r}")
    return errors


PROTOCOL_VERDICT = VerdictForm(
    {"schema": "honua.protocol-certification-fragment/v1"}, _protocol_certificate_errors,
)
VERDICT_FORMS = {
    "realtime": VerdictForm(
        {"format": "honua.sdk.realtime-conformance-evidence.v1"}, _realtime_evidence_errors,
    ),
    "sdk-python": PROTOCOL_VERDICT,
    "protocol-grpc": PROTOCOL_VERDICT,
    "protocol-mcp": PROTOCOL_VERDICT,
}


def _check_verdict(producer: Any, receipt: Any) -> list[str]:
    if not isinstance(receipt, dict):
        return ["receipt must be a JSON object"]
    errors = [
        f"receipt {key} is not pass: {receipt[key]!r}"
        for key in ("status", "result") if key in receipt and receipt[key] != "pass"
    ]
    form = VERDICT_FORMS.get(producer)
    if form is None or not matches_fields(receipt, form.marker):
        return [*errors, f"receipt does not state its verdict in a form known for producer {producer!r}"]
    return errors + form.errors(receipt)


def _check_timestamps(receipt: Any, now: datetime) -> list[str]:
    timestamps = list(values_at(receipt, TIME_KEYS))
    if not timestamps:
        return ["receipt has no generated timestamp"]
    errors: list[str] = []
    for path, value in timestamps:
        try:
            generated = parse_time(value, f"receipt generated timestamp at {path}")
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if generated > now + timedelta(minutes=5):
            errors.append(f"receipt timestamp is in the future at {path}")
        if now - generated > timedelta(hours=24):
            errors.append(f"receipt is stale at {path}")
    return errors


def validate_receipt(
    meta: dict[str, Any], receipt: Any, candidate: CandidateIdentity, now: datetime,
) -> dict[str, Any]:
    digest, source_sha = candidate
    errors = _check_verdict(meta.get("id"), receipt)
    if not meta.get("runId") or not meta.get("runAttempt") or not meta.get("artifactId"):
        errors.append("dispatcher metadata is missing immutable run/artifact identity")

    matching, identity_errors = _check_identities(receipt, digest)
    errors.extend(identity_errors)

    source_values = list(values_at(receipt, SOURCE_KEYS))
    if not source_values:
        errors.append("receipt has no candidate source revision")
    elif source_sha not in [value for _, value in source_values]:
        errors.append(f"receipt source revision does not name candidate {source_sha}")
    conflicting_sources = [path for path, value in source_values if value != source_sha]
    if conflicting_sources:
        errors.append(
            "receipt contains conflicting candidate source revision at "
            + ", ".join(conflicting_sources)
        )
    errors.extend(_check_timestamps(receipt, now))

    return {
        "id": meta.get("id"),
        "runId": meta.get("runId"),
        "runAttempt": meta.get("runAttempt"),
        "artifactId": meta.get("artifactId"),
        "status": "pass" if not errors else "fail",
        "errors": errors,
        "digestPaths": matching,
    }


def matches_fields(value: Any, expected: dict[str, Any]) -> bool:
    return isinstance(value, dict) and all(value.get(key) == field for key, field in expected.items())


def validate_python_identity(receipt: dict[str, Any], wheel: dict[str, str], revision: str) -> list[str]:
    if not isinstance(receipt, dict) or receipt.get("requirements_revision") != revision:
        return ["Python receipt has a different requirements revision"]
    observations = receipt.get("observations")
    if not isinstance(observations, list) or not observations:
        return ["Python receipt has no certification observations"]

    expected = {
        "client_version": wheel["version"],
        "producer_source_sha": wheel["sourceSha"],
        "client_package": {
            "filename": wheel["filename"],
            "sha256": wheel["digest"].removeprefix("sha256:"),
            "source": "pypi",
        },
    }
    expected_identity = {**expected, "requirements_revision": revision}
    errors = []
    for index, observation in enumerate(observations):
        if not matches_fields(observation, expected):
            errors.append(f"Python observation {index} differs from the manifest wheel identity")
            continue
        evidence = observation.get("evidence_receipt")
        if observation.get("result") == "skip" and evidence is None:
            continue
        identity = evidence.get("identity") if isinstance(evidence, dict) else None
        if not matches_fields(identity, expected_identity):
            errors.append(f"Python observation {index} receipt differs from the manifest wheel identity")
    return errors


def collect(
    directory: Path, candidate: CandidateIdentity, now: datetime,
    python_certification: PythonCertification | None = None,
) -> dict[str, Any]:
    digest, source_sha = candidate
    if not DIGEST.fullmatch(digest):
        raise ValueError("candidate image must be an exact sha256 digest")
    if not SHA.fullmatch(source_sha):
        raise ValueError("candidate source revision must be a full lowercase SHA")

    rows: list[dict[str, Any]] = []
    for metadata_path in sorted(directory.glob("*/metadata.json")):
        meta = json.loads(metadata_path.read_text(encoding="utf-8"))
        receipt_path = Path(str(meta.get("receipt", "")))
        if not receipt_path.is_file():
            rows.append({"id": meta.get("id"), "status": "fail", "errors": ["receipt file is missing"]})
            continue
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            rows.append({"id": meta.get("id"), "status": "fail", "errors": [f"receipt is unreadable JSON: {exc}"]})
            continue
        row = validate_receipt(meta, receipt, candidate, now)
        if meta.get("id") == "sdk-python" and python_certification is not None:
            row["errors"].extend(validate_python_identity(
                receipt, python_certification.wheel, python_certification.requirements_revision,
            ))
            if row["errors"]:
                row["status"] = "fail"
        rows.append(row)

    ids = {row.get("id") for row in rows}
    for required in sorted(VERDICT_FORMS.keys() - ids):
        rows.append({"id": required, "status": "fail", "errors": ["required post-candidate receipt is missing"]})
    result = {
        "schemaVersion": 1,
        "status": "pass" if ids >= VERDICT_FORMS.keys() and rows and all(row["status"] == "pass" for row in rows) else "fail",
        "candidate": {"sourceSha": source_sha, "imageDigest": digest},
        "evidence": rows,
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--candidate-digest", required=True)
    parser.add_argument("--candidate-source-sha", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--requirements-revision", required=True)
    args = parser.parse_args()

    import yaml

    try:
        manifest = yaml.safe_load(args.manifest.read_text(encoding="utf-8"))
        wheel = manifest["clientArtifacts"]["honua-sdk-python-wheel"]
        result = collect(
            args.evidence_dir,
            CandidateIdentity(args.candidate_digest, args.candidate_source_sha),
            datetime.now(timezone.utc),
            PythonCertification(wheel, args.requirements_revision),
        )
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
        print(f"[ERROR] candidate evidence collection: {exc}", file=sys.stderr)
        return 1
    print(f"candidate evidence: {result['status']} ({args.output})")
    return 0 if result["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
