#!/usr/bin/env python3
"""Phase 0 source-of-truth gate — validate platform-manifest.yaml + compatibility-matrix.yaml and
enforce compatibility drift.

This is the keystone gate for issue #1: the manifest + matrix are only a credible "source of truth
for iac<->server<->sdk<->db compatibility" if something *checks* them, and that check can FAIL.
Per AGENTS.md: a gate that can't fail is worse than no gate. The tests in tools/test_platform.py
prove each rule below reddens on a real violation.

Three kinds of check:

  STRUCTURE   — both files parse; required keys present; versions/ranges are well-formed; every
                client/component the matrix references exists in the manifest.

  COHERENCE   — the pinned set IS internally consistent: each component's pinned manifest version
                SATISFIES every compatibility-matrix range that names it; sha-pinned couplings
                (iac/helm -> server image, server -> db schema) agree between the two files.
                Bump a pin out of its range, or tighten a range past the pin, and this goes red.

  DRIFT       — compared against a git baseline (the PR base by default), a matrix range may only
                *widen* unless the contract's version is bumped. Narrowing a client's support
                window (raising a floor / lowering a ceiling) without a contract-version bump is a
                breaking change without the required version move -> FAIL. This is the
                manifest/matrix-level half of "a breaking change without a MAJOR bump fails CI";
                the wire-level detectors (buf/OpenAPI/public-API diff) live in the component repos
                (issues #2/#3).

Usage:
  python tools/validate_platform.py                  # structure + coherence (no baseline)
  python tools/validate_platform.py --baseline origin/main   # + drift vs that git ref
  python tools/validate_platform.py --no-drift       # explicitly skip drift even if a baseline exists
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

try:
    import yaml  # PyYAML
except ImportError as exc:  # pragma: no cover - dependency guard
    raise SystemExit("PyYAML is required: pip install pyyaml") from exc

sys.path.insert(0, str(Path(__file__).resolve().parent))
import semver  # noqa: E402  (local module, sibling file)
import trunk_reachability as tr  # noqa: E402
from component_versions import version_map  # noqa: E402
import platform_version  # noqa: E402
import deployment_qualification as dq  # noqa: E402
import release_promise_v2 as promise  # noqa: E402
from image_platforms import image_coordinate, image_platform_digests, verify_image_platform_digests  # noqa: E402
from image_requirement import label_rule  # noqa: E402
from execution_order import instant  # noqa: E402
sys.path.append(str(Path(__file__).resolve().parents[1] / "e2e"))  # after tools/: never shadows a tool module
import expected_ga_observation as ego  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = REPO_ROOT / "platform-manifest.yaml"
MATRIX_PATH = REPO_ROOT / "compatibility-matrix.yaml"
REQUIREMENTS_PATH = REPO_ROOT / "certification" / "protocol-certification-requirements.v1.json"
EXPECTED_GA_MANIFEST_PATH = REPO_ROOT / "e2e" / "expected-ga-manifest.json"
EXPECTED_GA_OBSERVATION_PATH = REPO_ROOT / "e2e" / "expected-ga-observation.json"

# A component pinned by sha (no release/tag yet) carries this sentinel instead of a semver version.
PRERELEASE_SENTINEL = "pre-release"
SHA_PREFIX = "sha:"

# The only legal non-digest value for honua-server.awsLambdaEcrDigest. ECR re-serialises the OCI
# manifest as Docker schema 2 on push, so that digest cannot be derived from GHCR (nor reproduced by
# a stock `registry:2`, which preserves the source digest) — it is only knowable after a real mirror.
# honua-release#99 tracks replacing it; e2e-cloud-aws.yml rejects it once HONUA_AWS_ROLE_ARN is set.
PENDING_ECR_MIRROR = "pending-ecr-mirror"
# 2026.1 ruling A certifies Lambda x86_64 only. arm64 remains outside the GA target.
LAMBDA_GA_ARCHITECTURE = "x86_64"
# Capability lifecycle vocabulary (compatibility-matrix.yaml `lifecycle:`); `internal` is ruling R29.
CAPABILITY_LIFECYCLES = ("ga", "preview", "experimental", "excluded", "internal")
# An internal capability carries no availability, performance or support claim (ruling R29).
INTERNAL_FORBIDDEN_FIELDS = frozenset({
    "availability", "performance", "support", "sla", "slo", "qualification", "qualificationReceipt",
    "releaseScope", "operatingEnvelope",
})
# A run page is not the receipt. The supported reference has to name the lane artifact.
LAMBDA_RECEIPT_NAME = "lambda-preview-receipt.json"
OPERATING_ENVELOPE_PATH = REPO_ROOT / "docs" / "2026.1-operating-envelope.md"
OPERATING_ENVELOPE_HEADING = "## 2026.1 deployment certification scope"
OPERATING_ENVELOPE_REQUIREMENTS = (
    ("production target", "AWS ECS on Fargate ARM64 (Graviton, `linux/arm64`) with RDS PostgreSQL/PostGIS, S3 and CloudFront"),
    ("installation path", "AWS Launch Stack CloudFormation template"),
    ("local evaluation scope", "Docker Compose is the single-host local evaluation quickstart"),
    ("unavailable artifacts", "no AWS Lambda image and no Helm chart"),
    ("Redis-free deployment", "No deployment needs Redis"),
)
FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
NPM_INTEGRITY_RE = re.compile(r"sha512-[A-Za-z0-9+/]+={0,2}")
NIGHTLY_VERSION_RE = re.compile(r"-nightly(?:\.|$)", re.IGNORECASE)
ALLOWED_ECOSYSTEMS = {"npm", "pypi", "nuget"}
ALLOWED_PUBLICATION_STATES = {"published", "promoted", "staged", "unpublished"}
ALLOWED_TRUSTED_EVENTS = {"push", "schedule", "workflow_dispatch", "workflow_run"}


@dataclass
class Findings:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    @property
    def ok(self) -> bool:
        return not self.errors


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_yaml_at_ref(ref: str, rel_path: str) -> dict | None:
    """Load a YAML file as it existed at a git ref. Returns None if the ref/path is unavailable
    (e.g. the file is brand new on this branch) — drift is then skipped for it, not failed."""
    try:
        out = subprocess.run(
            ["git", "show", f"{ref}:{rel_path}"],
            cwd=REPO_ROOT, capture_output=True, text=True, check=True,
        ).stdout
    except subprocess.CalledProcessError:
        return None
    try:
        return yaml.safe_load(out) or {}
    except yaml.YAMLError:
        return None


def _component_version_kind(comp: dict) -> str:
    """'semver' | 'sha' | 'invalid' — how a manifest component declares its version."""
    version = str(comp.get("version", "")).strip()
    if version == PRERELEASE_SENTINEL:
        return "sha" if str(comp.get("sha", "")).strip() else "invalid"
    return "semver" if semver.is_semver(version) else "invalid"


def check_platform_version_stamp(manifest: dict, f: Findings) -> None:
    """R22: a stamped imaged-component version is the label's platform version, beside bound bytes.

    The stamp is optional for an ordinary validate (the resolver runs before mint names the label).
    An exact candidate whose imaged identity is already bound must carry it (check_exact_candidate).
    The lock generator refuses an imaged component that carries none. What is stamped must agree,
    on artifactVersion and on a plain version alike (platform_version.stamp_errors).
    """
    for error in platform_version.stamp_errors(manifest):
        f.error(f"manifest: {error}")


def check_structure(manifest: dict, matrix: dict, f: Findings) -> None:
    for section in ("components", "experimental"):
        for name, component in (manifest.get(section) or {}).items():
            if not isinstance(component, dict):
                continue
            if "sourcePinnedOnly" in component and not isinstance(component["sourcePinnedOnly"], bool):
                f.error(f"manifest: {section}.{name}.sourcePinnedOnly must be a boolean")
            for group in ("contractVersions", "schemaVersions"):
                if group in component:
                    try:
                        versions = version_map(component[group],
                                               allow_empty=component.get("sourcePinnedOnly") is True)
                        if group == "schemaVersions" and "database" in versions and component.get("dbSchema") is not None:
                            if versions["database"] != str(component["dbSchema"]):
                                raise ValueError("database conflicts with dbSchema")
                    except ValueError as exc:
                        f.error(f"manifest: {section}.{name}.{group}: {exc}")
    for key in ("platformRelease", "status", "components", "protocolCertification"):
        if key not in manifest:
            f.error(f"manifest: missing required top-level key {key!r}")

    certification = manifest.get("protocolCertification") or {}
    cut = str(certification.get("candidateCutAt", "")).strip()
    try:
        parsed_cut = datetime.fromisoformat(cut.replace("Z", "+00:00"))
        if parsed_cut.tzinfo is None:
            raise ValueError
    except ValueError:
        f.error("manifest: protocolCertification.candidateCutAt must be a timezone-aware ISO-8601 timestamp")
    if not _full_sha(certification.get("serverCertificationProducerSha")):
        f.error(
            "manifest: protocolCertification.serverCertificationProducerSha must be a full "
            "40-character commit SHA"
        )
    elif certification.get("serverCertificationProducerSha") != (
        (manifest.get("components") or {}).get("honua-server") or {}
    ).get("sha"):
        f.error(
            "manifest: protocolCertification.serverCertificationProducerSha must match the "
            "frozen honua-server component SHA"
        )

    ledger = certification.get("ledger") or {}
    ledger_status = str(ledger.get("status", "")).strip()
    if ledger_status not in {"pending", "bound"}:
        f.error("manifest: protocolCertification.ledger.status must be 'pending' or 'bound'")
    if ledger.get("repository") != "honua-io/honua-evidence":
        f.error("manifest: protocol certification ledger must be owned by honua-io/honua-evidence")
    ledger_path = str(ledger.get("path", "")).strip()
    if not ledger_path or ledger_path.startswith("/") or ".." in ledger_path.split("/"):
        f.error("manifest: protocol certification ledger path must be a safe repository-relative path")
    if ledger_status == "bound":
        if not re.fullmatch(r"[0-9a-f]{40}", str(ledger.get("commit", "")), re.I):
            f.error("manifest: bound protocol certification ledger commit must be a full SHA")
        if not re.fullmatch(
            r"[0-9a-f]{40}", str(ledger.get("requirementsSourceRevision", "")), re.I
        ):
            f.error(
                "manifest: bound protocol certification ledger requirementsSourceRevision "
                "must be a full SHA"
            )
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(ledger.get("sha256", "")), re.I):
            f.error("manifest: bound protocol certification ledger sha256 must be an exact digest")
    elif ledger_status == "pending":
        if (
            ledger.get("commit") != "pending"
            or ledger.get("requirementsSourceRevision") != "pending"
            or ledger.get("sha256") != "pending"
        ):
            f.error(
                "manifest: pending protocol certification ledger must use explicit pending commit, "
                "requirements source, and digest sentinels"
            )
        if manifest.get("status") == "released":
            f.error("manifest: a released platform cannot have a pending protocol certification ledger")

    components = manifest.get("components") or {}
    if not isinstance(components, dict) or not components:
        f.error("manifest: 'components' must be a non-empty mapping")
        return

    for name, comp in components.items():
        comp = comp or {}
        kind = _component_version_kind(comp)
        if kind == "invalid":
            f.error(
                f"manifest: component {name!r} has neither a valid semver 'version' nor a "
                f"'{PRERELEASE_SENTINEL}' + sha pin (version={comp.get('version')!r}, sha={comp.get('sha')!r})"
            )
        if kind == "sha" and not comp.get("sha"):
            f.error(f"manifest: component {name!r} is {PRERELEASE_SENTINEL} but has no sha")
        if comp.get("image"):
            try:
                platforms = image_platform_digests(comp.get("platformDigests"),
                                                  index_digest=comp.get("digest"),
                                                  architectures=comp.get("architectures"))
                if set(platforms) != {"amd64", "arm64"}:
                    raise ValueError("2026.1 image requires both amd64 and arm64 platform digests")
            except (TypeError, ValueError) as exc:
                f.error(f"manifest: {name}.platformDigests: {exc}")

    check_platform_version_stamp(manifest, f)

    server = components.get("honua-server") or {}
    ecs_architecture = str(server.get("awsEcsArchitecture", "")).strip()
    if ecs_architecture not in {"arm64", "x86_64"}:
        f.error(
            "manifest: honua-server.awsEcsArchitecture must explicitly select arm64 or x86_64, "
            f"got {ecs_architecture!r}"
        )
    lambda_architecture = str(server.get("awsLambdaArchitecture", "")).strip()
    if lambda_architecture and lambda_architecture != LAMBDA_GA_ARCHITECTURE:
        f.error(
            "manifest: honua-server.awsLambdaArchitecture must be x86_64 when declared, "
            f"got {lambda_architecture!r}"
        )

    # awsLambdaEcrDigest is the digest ECR assigns AFTER the OCI->schema-2 conversion, so it can only
    # be learned by actually pushing to ECR. Exactly two values are legal: a real digest, or the one
    # documented sentinel (honua-release#99). Anything else — a stale digest from a previous pin, an
    # invented one, "TBD" — is rejected here rather than sailing past the cloud gate's regex.
    ecr_digest = str(server.get("awsLambdaEcrDigest", "")).strip()
    from mint_nightly_lock import lambda_pins_exempt
    absent_preview_lambda = lambda_pins_exempt(server, matrix.get('deploy', {}))
    if not absent_preview_lambda and ecr_digest != PENDING_ECR_MIRROR and not re.fullmatch(r"sha256:[0-9a-f]{64}", ecr_digest):
        f.error(
            f"manifest: honua-server.awsLambdaEcrDigest must be an exact sha256:<64hex> digest or "
            f"the literal {PENDING_ECR_MIRROR!r} sentinel, got {ecr_digest!r}"
        )

    # Rollback certification dereferences this exact child, not the multi-arch index in `digest`.
    platform_digests = server.get("platformDigests") if isinstance(server.get("platformDigests"), dict) else {}
    if not DIGEST_RE.fullmatch(str(platform_digests.get("amd64", ""))):
        f.error("manifest: honua-server.platformDigests.amd64 must be the exact linux/amd64 image digest")

    # Matrix ranges must parse, and every named client/component must exist in the manifest.
    for contract, body in (matrix.get("contracts") or {}).items():
        for client, spec in (body.get("clients") or {}).items():
            if client not in components:
                f.error(f"matrix: contract {contract!r} names unknown client {client!r} (not in manifest)")
            try:
                semver.parse_range(spec)
            except semver.InvalidRange as e:
                f.error(f"matrix: contract {contract!r} client {client!r} has bad range {spec!r}: {e}")

    for section in ("deploy", "data"):
        for comp_name in (matrix.get(section) or {}):
            if comp_name not in components:
                f.error(f"matrix: {section} names unknown component {comp_name!r} (not in manifest)")

    _check_client_artifacts(manifest.get("clientArtifacts"), f)
    _check_evidence_sources(manifest.get("evidenceSources"), f)
    _check_candidate_binding(manifest, f)


PENDING = "pending"


def _digest_or_pending(value: object) -> bool:
    return value == PENDING or bool(DIGEST_RE.fullmatch(str(value or "")))


def _check_installer(installer: object, f: Findings) -> None:
    if not isinstance(installer, dict):
        f.error("manifest: installer is required: the installer commit and its candidate package")
        return
    if not _full_sha(installer.get("sha")):
        f.error("manifest: installer.sha must be a full 40-character commit SHA")
    package = installer.get("package")
    if not isinstance(package, dict):
        f.error("manifest: installer.package must declare url, manifestSha256 and templateSha256")
        return
    url = package.get("url")
    if url != PENDING and not re.fullmatch(r"https://\S+/", str(url or "")):
        f.error("manifest: installer.package.url must be the candidate prefix https URL or pending")
    for key in ("manifestSha256", "templateSha256"):
        if not _digest_or_pending(package.get(key)):
            f.error(f"manifest: installer.package.{key} must be sha256:<64hex> or pending")


def _check_candidate_binding(manifest: dict, f: Findings) -> None:
    """The candidate pins the installer, the Console bundle with its Studio release, and the server label."""
    _check_installer(manifest.get("installer"), f)
    components = manifest.get("components") or {}
    server = components.get("honua-server") or {}
    if not semver.is_semver(str(server.get("releaseVersion", ""))):
        f.error("manifest: honua-server.releaseVersion must be the exact version label baked into the image")
    console = components.get("honua-console") or {}
    if not DIGEST_RE.fullmatch(str(console.get("artifactSha256", ""))) or not console.get("artifactVersion"):
        f.error("manifest: honua-console must pin its static bundle (artifactSha256 and artifactVersion)")
    studio = console.get("studio")
    if (not isinstance(studio, dict) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", str(studio.get("tag", "")))
            or not DIGEST_RE.fullmatch(str(studio.get("assetSha256", "")))
            or not _full_sha(studio.get("sourceCommit"))):
        f.error("manifest: honua-console.studio must pin tag, assetSha256 and sourceCommit")


def check_image_label_rules(manifest: dict, f: Findings) -> None:
    for name, component in (manifest.get("components") or {}).items():
        try:
            label_rule((component or {}).get("imageLabels"))
        except ValueError as error:
            f.error(f"manifest: component {name!r}: {error}")


def check_bound_catalog_pin_coherence(manifest: dict, requirements: dict, f: Findings) -> None:
    """A bound ledger may only certify the SDK producers frozen by the manifest."""
    ledger = ((manifest.get("protocolCertification") or {}).get("ledger") or {})
    if ledger.get("status") != "bound":
        return

    components = manifest.get("components") or {}
    source_revisions = requirements.get("source_revisions")
    if not isinstance(source_revisions, dict):
        f.error("manifest: bound protocol certification ledger requires catalog source_revisions")
        return
    artifacts = manifest.get("clientArtifacts") or {}
    for source, component, artifact in (
        ("sdk-dotnet", "honua-sdk-dotnet", "honua-sdk-dotnet"),
        ("sdk-python", "honua-sdk-python", "honua-sdk-python-wheel"),
        ("sdk-js", "honua-sdk-js", "honua-sdk-js"),
    ):
        manifest_sha = (components.get(component) or {}).get("sha")
        producer = source_revisions.get(source)
        catalog_sha = producer.get("commit") if isinstance(producer, dict) else None
        if not _full_sha(catalog_sha) or catalog_sha != manifest_sha:
            f.error(
                "manifest: bound protocol certification ledger requires catalog source_revisions."
                f"{source}.commit to equal components.{component}.sha "
                f"(catalog={catalog_sha or 'missing'}, manifest={manifest_sha or 'missing'})"
            )
        published = artifacts.get(artifact)
        published_sha = published.get("sourceSha") if isinstance(published, dict) else None
        if not _full_sha(published_sha) or catalog_sha != published_sha:
            f.error(
                "manifest: bound protocol certification ledger requires catalog source_revisions."
                f"{source}.commit to equal clientArtifacts.{artifact}.sourceSha "
                f"(catalog={catalog_sha or 'missing'}, published={published_sha or 'missing'})"
            )


def _mapping(value: object, path: str, f: Findings) -> dict:
    if not isinstance(value, dict) or not value:
        f.error(f"manifest: {path} must be a non-empty mapping")
        return {}
    return value


def _full_sha(value: object) -> bool:
    return bool(FULL_SHA_RE.fullmatch(str(value or "")))


def _check_client_artifacts(value: object, f: Findings) -> None:
    for name, artifact in _mapping(value, "clientArtifacts", f).items():
        path = f"clientArtifacts.{name}"
        if not isinstance(artifact, dict):
            f.error(f"manifest: {path} must be a mapping")
            continue
        ecosystem = artifact.get("ecosystem")
        if ecosystem not in ALLOWED_ECOSYSTEMS:
            f.error(f"manifest: {path}.ecosystem must be one of {sorted(ALLOWED_ECOSYSTEMS)}")
        for key in ("package", "version", "repository"):
            if not str(artifact.get(key, "")).strip():
                f.error(f"manifest: {path}.{key} is required")
        if not semver.is_semver(str(artifact.get("version", ""))):
            f.error(f"manifest: {path}.version must be an exact semver")
        if not _full_sha(artifact.get("sourceSha")):
            f.error(f"manifest: {path}.sourceSha must be a full 40-character commit SHA")
        state = artifact.get("publicationState")
        if state not in ALLOWED_PUBLICATION_STATES:
            f.error(f"manifest: {path}.publicationState must be one of {sorted(ALLOWED_PUBLICATION_STATES)}")
        if not isinstance(artifact.get("targets"), list) or not artifact["targets"]:
            f.error(f"manifest: {path}.targets must be a non-empty list")
        elif any(not isinstance(target, str) or not target.strip() for target in artifact["targets"]):
            f.error(f"manifest: {path}.targets must contain non-empty strings")
        if "required" in artifact and not isinstance(artifact["required"], bool):
            f.error(f"manifest: {path}.required must be a boolean")
        if artifact.get("source") not in {None, "registry", "local", "checkout", "build"}:
            f.error(f"manifest: {path}.source names an unsupported package source")
        digest, integrity = artifact.get("digest"), artifact.get("integrity")
        if digest is not None and not DIGEST_RE.fullmatch(str(digest)):
            f.error(f"manifest: {path}.digest must be sha256:<64hex>")
        if integrity is not None and not NPM_INTEGRITY_RE.fullmatch(str(integrity)):
            f.error(f"manifest: {path}.integrity must be an npm sha512 SRI value")
        if ecosystem == "npm" and digest is not None:
            f.error(f"manifest: {path} must use integrity, not digest, for npm bytes")
        if ecosystem == "npm" and integrity is None:
            f.error(f"manifest: {path} requires npm integrity for immutable package bytes")
        if ecosystem != "npm" and integrity is not None:
            f.error(f"manifest: {path} must use digest, not npm integrity")
        if ecosystem in {"pypi", "nuget"} and digest is None:
            f.error(f"manifest: {path} requires a sha256 digest for immutable package bytes")
        if ecosystem == "pypi" and not str(artifact.get("filename", "")).strip():
            f.error(f"manifest: {path}.filename is required for an exact wheel pin")
        if ecosystem == "nuget" and artifact.get("registry") not in {"github-packages", "nuget.org"}:
            f.error(f"manifest: {path}.registry must identify GitHub Packages or nuget.org")
        if ecosystem == "nuget" and artifact.get("registry") == "nuget.org" and not str(artifact.get("filename", "")).strip():
            f.error(f"manifest: {path}.filename is required for an exact nuget.org pin")


def _check_evidence_sources(value: object, f: Findings) -> None:
    for name, source in _mapping(value, "evidenceSources", f).items():
        path = f"evidenceSources.{name}"
        if not isinstance(source, dict):
            f.error(f"manifest: {path} must be a mapping")
            continue
        for key in ("repository", "workflowPath", "trustedBranch", "artifactIdentity", "evidencePolicyRevision"):
            if not str(source.get(key, "")).strip():
                f.error(f"manifest: {path}.{key} is required")
        if not _full_sha(source.get("producerSha")):
            f.error(f"manifest: {path}.producerSha must be a full 40-character commit SHA")
        events = source.get("trustedEvents")
        if not isinstance(events, list) or not events or any(e not in ALLOWED_TRUSTED_EVENTS for e in events):
            f.error(f"manifest: {path}.trustedEvents contains an unsupported or empty event set")
        if "required" in source and not isinstance(source["required"], bool):
            f.error(f"manifest: {path}.required must be a boolean")


def check_legacy_evidence_pin_coherence(manifest: dict, evidence_config: dict | None, f: Findings) -> None:
    """Keep compatibility copies from becoming a second source of pin truth."""
    if evidence_config is None:
        return
    sources = manifest.get("evidenceSources") or {}
    pairs = (("demos", "demos", "sourceRef"),)
    for source_name, section, field_name in pairs:
        canonical = str((sources.get(source_name) or {}).get("producerSha", ""))
        legacy = str((evidence_config.get(section) or {}).get(field_name, ""))
        if canonical and legacy and canonical != legacy:
            f.error(
                f"coherence: evidenceSources.{source_name}.producerSha={canonical} disagrees with "
                f"certification/conformance-evidence.yaml {section}.{field_name}={legacy}"
            )


def _nightly_version_entries(manifest: dict):
    for name, artifact in (manifest.get("clientArtifacts") or {}).items():
        if isinstance(artifact, dict) and artifact.get("required", True) is not False:
            yield f"clientArtifacts.{name}.version", str(artifact.get("version") or "")
    for name, comp in (manifest.get("components") or {}).items():
        if isinstance(comp, dict):
            yield f"components.{name}.version", str(comp.get("version") or "")
            yield f"components.{name}.artifactVersion", str(comp.get("artifactVersion") or "")


def _check_no_nightly_versions(manifest: dict, f: Findings) -> None:
    for path, value in _nightly_version_entries(manifest):
        if NIGHTLY_VERSION_RE.search(value):
            f.error(f"exact-candidate: {path} {value!r} must not be a nightly prerelease")


def check_exact_candidate(
    manifest: dict, f: Findings, reachability_client: tr.APIClient | None = None,
    ledger_produced_later: bool = False,
) -> None:
    """Reject placeholders/fallbacks that cannot certify exact published release bytes.

    `ledger_produced_later` is only for runs that do not certify: the nightly resolver, whose
    protocol-ledger job produces and binds the ledger for this candidate and re-runs the full check
    before the candidate exists, and release-train's freeze_only qualification lock (CLI
    `--protocol-ledger produce`), which authenticates candidate inputs and certifies nothing. It waives
    only the bound-status requirement and a pending installer package; check_structure still refuses a
    malformed ledger or package, and no promise receipt can match a pending package.
    """
    ledger = (manifest.get("protocolCertification") or {}).get("ledger") or {}
    if ledger.get("status") != "bound" and not ledger_produced_later:
        f.error("exact-candidate: protocol certification ledger must be bound before certification")
    candidate = manifest.get("candidate") or {}
    ref_source = candidate.get("refSource")
    if ref_source != "trunk":
        f.error(
            "exact-candidate: candidate.refSource must be 'trunk'; "
            f"dispatched ref was {ref_source!r}"
        )
    server = ((manifest.get("components") or {}).get("honua-server") or {})
    if not server.get("image") or not DIGEST_RE.fullmatch(str(server.get("digest", ""))):
        f.error("exact-candidate: components.honua-server requires an image and immutable digest")
    # A trunk refSource alone proves nothing about WHICH commit was dispatched: a manifest could
    # claim trunk while pinning (and certifying) a different build. Bind the dispatch ref to the
    # pinned component so the source claim and the certified bytes are about the same commit.
    ref = str(candidate.get("ref", ""))
    server_sha = str(server.get("sha", ""))
    if not _full_sha(ref):
        f.error("exact-candidate: candidate.ref must be a full 40-character commit SHA")
    elif ref != server_sha:
        f.error(
            "exact-candidate: candidate.ref must equal components.honua-server.sha; "
            f"candidate.ref={ref} but the pinned server sha is {server_sha or '<missing>'}"
        )
    for name, artifact in (manifest.get("clientArtifacts") or {}).items():
        path = f"clientArtifacts.{name}"
        if artifact.get("required", True) is False:
            continue
        if artifact.get("publicationState") not in {"published", "promoted"}:
            f.error(f"exact-candidate: {path} does not name published/promoted bytes")
        if not (artifact.get("digest") or artifact.get("integrity")):
            f.error(f"exact-candidate: {path} lacks an immutable digest/integrity pin")
        version = str(artifact.get("version", ""))
        if version in {"", "latest", "next", "local", "pre-release"} or any(c in version for c in "*^~<>"):
            f.error(f"exact-candidate: {path}.version is floating or local")
        source_mode = artifact.get("source")
        if source_mode not in {None, "registry"}:
            f.error(f"exact-candidate: {path} cannot use source={source_mode}; checkout/build fallbacks are forbidden")
    _check_no_nightly_versions(manifest, f)
    package = (manifest.get("installer") or {}).get("package") or {}
    if PENDING in package.values() and not ledger_produced_later:
        f.error("exact-candidate: installer.package is pending; the candidate freeze must publish and bind it")
    for name, source in (manifest.get("evidenceSources") or {}).items():
        if source.get("required", True) and not _full_sha(source.get("producerSha")):
            f.error(f"exact-candidate: evidenceSources.{name} lacks a trusted immutable producer pin")
    if reachability_client is not None:
        try:
            tr.verify_manifest_pins(manifest, reachability_client)
        except tr.ReachabilityError as exc:
            f.error(f"exact-candidate: {exc}")
        check_console_studio_lock(manifest, reachability_client, f)
    # R22: once an imaged component's bytes are bound, an exact candidate must name them with the
    # label's platform version. An absent stamp is not a license to attest some other version.
    # A component whose identity is not bound stays optional here; the generator still refuses it,
    # and manual freeze now fails closed on that refusal.
    release = str(manifest.get("platformRelease", ""))
    try:
        expected_version = platform_version.artifact_version(release)
    except ValueError as exc:
        f.error(f"exact-candidate: platformRelease {exc}")
        expected_version = None
    components = manifest.get("components") or {}
    for name in platform_version.IMAGED_COMPONENTS:
        comp = components.get(name)
        if not isinstance(comp, dict) or platform_version.unbound_identity(comp):
            continue
        if expected_version is not None and comp.get("artifactVersion") != expected_version:
            f.error(
                f"exact-candidate: {name}.artifactVersion {comp.get('artifactVersion')!r} must be the "
                f"platform version {expected_version!r} of platformRelease {release!r} (R22)"
            )


STUDIO_LOCK_PATH = "scripts/studio-release.lock.json"


def check_console_studio_lock(manifest: dict, client: tr.APIClient, f: Findings) -> None:
    """The Studio pin is the one the pinned Console commit serves."""
    console = (manifest.get("components") or {}).get("honua-console") or {}
    studio = console.get("studio") or {}
    path = f"repos/honua-io/honua-console/contents/{STUDIO_LOCK_PATH}?ref={console.get('sha')}"
    try:
        lock = json.loads(base64.b64decode(client.json(path)["content"]))
    except (tr.ReachabilityError, KeyError, TypeError, ValueError) as exc:
        f.error(f"exact-candidate: cannot read the Console Studio lock at the pinned sha: {exc}")
        return
    served = {"tag": lock.get("tag"), "assetSha256": "sha256:" + str(lock.get("sha256")),
              "sourceCommit": lock.get("sourceCommit")}
    if served != studio:
        f.error(f"exact-candidate: honua-console.studio {studio} differs from the Console's {STUDIO_LOCK_PATH} {served}")


def _local_workflow_exists(repo: str, workflow: str) -> bool:
    return repo != "honua-io/honua-release" or (REPO_ROOT / ".github" / "workflows" / workflow).is_file()


def github_trunk_success(client: tr.APIClient):
    """last_trunk_success(repo, workflow) for release_promise_v2.liveness_problems, read from the Actions API."""
    def last_trunk_success(repo: str, workflow: str):
        if not _local_workflow_exists(repo, workflow):
            raise FileNotFoundError(workflow)
        path = f"repos/{repo}/actions/workflows/{workflow}/runs?branch=trunk&status=success&per_page=1"
        try:
            runs = client.json(path).get("workflow_runs") or []
        except tr.ReachabilityError as exc:
            if "404" in str(exc) or "Not Found" in str(exc):
                raise FileNotFoundError(workflow) from exc
            raise
        return instant(runs[0].get("created_at")) if runs else None
    return last_trunk_success


def check_release_promise(f: Findings, last_trunk_success=None, now: datetime | None = None) -> None:
    """The v2 contract and rulings are well formed, and every built row's producer exists and passed recently.

    Without `last_trunk_success` only local producer workflows are checked for existence."""
    try:
        contract = promise.load_contract()
        rulings = json.loads(promise.RULINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        f.error(f"release promise: {exc}")
        return
    for problem in promise.rulings_problems(rulings):
        f.error(f"release promise: {problem}")
    moment = now or datetime.now(timezone.utc)
    if last_trunk_success is None:
        def last_trunk_success(repo, workflow):
            if not _local_workflow_exists(repo, workflow):
                raise FileNotFoundError(workflow)
            return moment
    try:
        problems = promise.liveness_problems(contract, last_trunk_success, moment)
    except tr.ReachabilityError as exc:
        problems = [f"release promise: producer history is unavailable: {exc}"]
    for problem in problems:
        f.error(problem)


# coherence — the pinned set satisfies the matrix
def qualification_candidate_digest(manifest: dict) -> str:
    """Bind a receipt reference to every parsed candidate manifest field, without a matrix cycle."""
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def check_operating_envelope(text: str, f: Findings) -> None:
    """Check the published deployment boundaries without claiming qualification."""
    start = text.find(OPERATING_ENVELOPE_HEADING)
    if start < 0:
        f.error("operating envelope is missing the 2026.1 deployment certification scope")
        return
    rest = text[start + len(OPERATING_ENVELOPE_HEADING):]
    next_heading = rest.find("\n## ")
    section = rest if next_heading < 0 else rest[:next_heading]
    normalized = " ".join(section.replace("**", "").split())
    for label, needle in OPERATING_ENVELOPE_REQUIREMENTS:
        if needle not in normalized:
            f.error(f"operating envelope is missing the {label} boundary ({needle!r})")


def check_deploy_qualification(manifest: dict, matrix: dict, f: Findings, *, exact_candidate: bool,
                               deployment_phase: str = "ga",
                               deployment_qualification: dict | None = None) -> None:
    """A GA scope ruling is not qualification (quality contract §4.2)."""
    if deployment_phase not in {"ga", "candidate-precut"}:
        f.error("deployment qualification phase must be ga or candidate-precut")
        return
    proofs = deployment_qualification or {}
    for component, deployments in (matrix.get("deploy") or {}).items():
        for target, deployment in (deployments or {}).items():
            if not isinstance(deployment, dict):
                continue  # Existing image/version coupling fields are scalars.
            architectures = deployment.get("architectures", {})
            if not isinstance(architectures, dict):
                f.error(f"matrix: deploy.{component}.{target}.architectures must be a mapping")
                continue
            if component == "honua-server" and target == "awsLambda" and set(architectures) != {LAMBDA_GA_ARCHITECTURE}:
                f.error(
                    "matrix: deploy.honua-server.awsLambda.architectures must declare exactly x86_64 "
                    "(release#282)"
                )
            for architecture, row in architectures.items():
                path = f"deploy.{component}.{target}.architectures.{architecture}"
                if not isinstance(row, dict):
                    f.error(f"matrix: {path} must be a mapping")
                    continue
                status, qualification = row.get("status"), row.get("qualification")
                if status == "ga-target" and qualification != "pending":
                    f.error(f"matrix: {path}: ga-target requires qualification: pending; promote only with a passed receipt")
                if target == "awsLambda" and status == "ga-target" and "qualificationReceipt" in row:
                    f.error(
                        f"matrix: {path}: pending Lambda GA target must not carry a qualificationReceipt"
                    )
                if exact_candidate and (status == "ga-target" or row.get("releaseScope") == "ga-target") and status != "supported":
                    if (deployment_phase == "candidate-precut" and component == "honua-server"
                            and target == "awsLambda" and architecture == "x86_64"
                            and status == "ga-target" and qualification == "pending"):
                        proof = proofs.get(target)
                        try:
                            if not isinstance(proof, dq.VerifiedQualification):
                                raise dq.QualificationError("verified before-execution Lambda proof is missing")
                            proof.require_current(manifest, OPERATING_ENVELOPE_PATH.read_bytes())
                            if proof.receipt.get("phase") != "candidate-precut":
                                raise dq.QualificationError("Lambda proof has the wrong qualification phase")
                        except (OSError, ValueError) as exc:
                            f.error(f"exact-candidate: {path}: candidate-precut refused: {exc}")
                    else:
                        f.error(f"exact-candidate: {path}: GA target, qualification pending; requires supported + passed + candidate-bound qualificationReceipt")
                if status != "supported":
                    continue
                if qualification != "passed":
                    f.error(f"matrix: {path}: supported requires qualification: passed (got {qualification!r}); use ga-target + pending until qualified")
                receipt = row.get("qualificationReceipt")
                if not isinstance(receipt, dict):
                    f.error(f"matrix: {path}: supported requires a candidate-bound qualificationReceipt reference")
                    continue
                if receipt.get("schema") == dq.RECEIPT_SCHEMA:
                    proof = proofs.get(target)
                    try:
                        if (target != "awsEks" or component != "honua-helm" or architecture != "x86_64"
                                or not isinstance(proof, dq.VerifiedEksQualification)):
                            raise dq.QualificationError("versioned supported proof requires the full EKS bill")
                        proof.require_current(manifest, OPERATING_ENVELOPE_PATH.read_bytes())
                        if receipt != proof.reference():
                            raise dq.QualificationError("supported reference differs from verified EKS input binding")
                    except (OSError, ValueError) as exc:
                        f.error(f"matrix: {path}.qualificationReceipt: {exc}")
                    continue
                if "schema" in receipt:
                    f.error(f"matrix: {path}.qualificationReceipt has an unknown binding schema")
                    continue
                url = receipt.get("url")
                try:
                    parsed = urlparse(url) if isinstance(url, str) else None
                    valid_url = parsed and parsed.scheme == "https" and parsed.hostname and parsed.path not in {"", "/"}
                except ValueError:
                    valid_url = False
                if not valid_url:
                    f.error(f"matrix: {path}.qualificationReceipt.url must reference an HTTPS receipt")
                elif target == "awsLambda" and parsed.path.rsplit("/", 1)[-1] != LAMBDA_RECEIPT_NAME:
                    f.error(
                        f"matrix: {path}.qualificationReceipt.url must name {LAMBDA_RECEIPT_NAME}; "
                        "a run page or other HTTPS URL is not the receipt"
                    )
                if receipt.get("candidateManifestDigest") != qualification_candidate_digest(manifest):
                    f.error(f"matrix: {path}.qualificationReceipt.candidateManifestDigest must match the exact candidate manifest; missing or wrong-candidate receipt")


def check_capability_lifecycle(matrix: dict, f: Findings, expected_ga: dict | None = None) -> None:
    """Capability rows use the declared lifecycle vocabulary; internal rows make no customer claim."""
    vocabulary = matrix.get("lifecycle")
    if not isinstance(vocabulary, dict) or set(vocabulary) != set(CAPABILITY_LIFECYCLES):
        f.error(f"matrix: lifecycle must define exactly {list(CAPABILITY_LIFECYCLES)}")
    elif not all(isinstance(text, str) and text.strip() for text in vocabulary.values()):
        f.error("matrix: every lifecycle value needs a non-empty definition")
    capabilities = matrix.get("capabilities") or {}
    if not isinstance(capabilities, dict):
        f.error("matrix: capabilities must be a mapping")
        return
    ga_keys = set((expected_ga or {}).get("expectedGa") or [])
    ga_keys |= set(ego.legacy_ids(expected_ga or {}).values())  # a declared legacy id counts as its policy id
    for name, row in capabilities.items():
        path = f"capabilities.{name}"
        if not isinstance(row, dict):
            f.error(f"matrix: {path} must be a mapping")
            continue
        lifecycle = row.get("lifecycle")
        if lifecycle not in CAPABILITY_LIFECYCLES:
            f.error(f"matrix: {path}.lifecycle must be one of {list(CAPABILITY_LIFECYCLES)} (got {lifecycle!r})")
            continue
        keys = row.get("capabilityKeys", [])
        if not isinstance(keys, list) or not all(isinstance(k, str) and k.strip() for k in keys):
            f.error(f"matrix: {path}.capabilityKeys must be a list of capability-matrix keys")
            continue
        if lifecycle == "internal" and not keys:
            f.error(
                f"matrix: {path}.capabilityKeys must name at least one capability-matrix key "
                "when lifecycle is internal (ruling R29)"
            )
            continue
        if lifecycle != "internal":
            continue
        claims = sorted(INTERNAL_FORBIDDEN_FIELDS & set(row))
        if claims:
            f.error(f"matrix: {path}: internal capability must not carry {claims} (ruling R29)")
        counted = sorted(ga_keys & set(keys))
        if counted:
            f.error(f"matrix: {path}: internal keys {counted} are counted in the expected-GA manifest (ruling R29)")


def check_registry_platform_digests(manifest: dict, f: Findings, verify=None) -> None:
    """Every imaged component's declared platform digests are its registry index's Linux children."""
    verify = verify or verify_image_platform_digests
    for name, component in (manifest.get("components") or {}).items():
        if component.get("image"):
            try:
                verify({**component, "coordinate": image_coordinate(component["image"])})
            except (OSError, TypeError, ValueError) as exc:
                f.error(f"manifest: {name}.platformDigests: {exc}")


def check_expected_ga_snapshot_pin(manifest: dict, policy: dict | None, observation: dict | None,
                                   f: Findings) -> None:
    """The expected-GA observation was generated from a boot of THIS candidate's honua-server.

    The nightly generates e2e/expected-ga-observation.json (tools/expected_ga_snapshot.py) from a
    boot of the resolved server and binds it here, before any cloud cell is paid for. An observation
    of another server sha, index digest or booted child, or one with no binding, refuses the
    candidate; so does a reviewed policy id (e2e/expected-ga-manifest.json) the boot did not
    advertise supported=true (honua-release#183).
    """
    server = (manifest.get("components") or {}).get("honua-server") or {}
    if not isinstance(server.get("sha"), str) or not server.get("sha"):
        return  # structure checks report a missing server sha
    errors = ego.binding_errors(observation, server)
    if not errors:
        errors = ego.policy_errors(policy, observation)
    for error in errors:
        f.error(f"expected-ga: {error}")


def check_coherence(manifest: dict, matrix: dict, f: Findings) -> None:
    components = manifest.get("components") or {}

    # 1. Every pinned semver version satisfies every matrix range that names it.
    for contract, body in (matrix.get("contracts") or {}).items():
        for client, spec in (body.get("clients") or {}).items():
            comp = components.get(client)
            if comp is None:
                continue  # already an error in check_structure
            if _component_version_kind(comp) != "semver":
                # sha-pinned (un-released) client: the matrix floor is its declared (un-shipped)
                # version; there is no shippable semver to satisfy yet. Skip — not a violation.
                continue
            version = str(comp["version"]).strip()
            try:
                if not semver.satisfies(version, spec):
                    f.error(
                        f"coherence: {client} is pinned at {version} in the manifest but does NOT "
                        f"satisfy the {contract!r} contract range {spec!r} in the matrix"
                    )
            except (semver.InvalidRange, semver.InvalidVersion) as e:
                f.error(f"coherence: cannot test {client} {version!r} against {spec!r}: {e}")

    # 2. sha-pinned deploy/data couplings agree across the two files.
    server = components.get("honua-server") or {}
    server_sha = str(server.get("sha", "")).strip()
    for comp_name, body in (matrix.get("deploy") or {}).items():
        for field_name in ("deploysServerImage", "appVersion"):
            val = str((body or {}).get(field_name, "")).strip()
            if val.startswith(SHA_PREFIX):
                pinned = val[len(SHA_PREFIX):]
                if server_sha and pinned != server_sha:
                    f.error(
                        f"coherence: matrix deploy.{comp_name}.{field_name} pins server "
                        f"sha {pinned} but the manifest pins honua-server at {server_sha}"
                    )

    matrix_db = str(((matrix.get("data") or {}).get("honua-server") or {}).get("requiresDbSchema", "")).strip()
    manifest_db = str(server.get("dbSchema", "")).strip()
    if matrix_db and manifest_db and not matrix_db.startswith(">") and matrix_db != manifest_db:
        f.error(
            f"coherence: matrix data.honua-server.requiresDbSchema={matrix_db!r} disagrees with "
            f"manifest honua-server.dbSchema={manifest_db!r}"
        )

    # The metadata graph schema is schemaVersions.metadata. contractVersions.metadata is the API id.
    # The resolver copies schemaVersions from the server declaration at the selected sha, so the
    # key is absent until honua-server declares it; absence is not an error (requiring it would make
    # every resolved candidate refuse). Once declared it must be the graph schema the matrix records.
    matrix_metadata = str(((matrix.get("data") or {}).get("honua-server") or {}).get("metadataSchema", "")).strip()
    manifest_metadata = str(((server.get("schemaVersions") or {}).get("metadata") or "")).strip()
    metadata_api = str(((server.get("contractVersions") or {}).get("metadata") or "")).strip()
    if not manifest_metadata:
        if matrix_metadata:
            f.warn(
                f"coherence: honua-server.schemaVersions.metadata is not declared yet; the matrix "
                f"records metadataSchema={matrix_metadata!r} (honua-server release/component-versions.json "
                f"must declare it)"
            )
    elif metadata_api and manifest_metadata == metadata_api:
        f.error(
            "coherence: honua-server.schemaVersions.metadata must be the graph schema, "
            "not the metadata API identifier"
        )
    elif matrix_metadata != manifest_metadata:
        f.error(
            f"coherence: matrix data.honua-server.metadataSchema={matrix_metadata!r} disagrees with "
            f"manifest honua-server.schemaVersions.metadata={manifest_metadata!r}"
        )


# drift — a range may only widen unless the contract version bumped
def _range_or_none(spec: str) -> semver.Range | None:
    try:
        return semver.parse_range(spec)
    except semver.InvalidRange:
        return None


def check_drift(matrix: dict, baseline: dict, f: Findings) -> None:
    base_contracts = baseline.get("contracts") or {}
    cur_contracts = matrix.get("contracts") or {}

    for contract, cur_body in cur_contracts.items():
        base_body = base_contracts.get(contract)
        if base_body is None:
            continue  # new contract surface — nothing to compare
        contract_bumped = str(cur_body.get("version", "")) != str(base_body.get("version", ""))

        cur_clients = cur_body.get("clients") or {}
        base_clients = base_body.get("clients") or {}

        for client, base_spec in base_clients.items():
            if client not in cur_clients:
                if not contract_bumped:
                    f.error(
                        f"drift: client {client!r} was dropped from contract {contract!r} without a "
                        f"contract-version bump (dropping a supported client is breaking)"
                    )
                continue
            base_range = _range_or_none(base_spec)
            cur_range = _range_or_none(cur_clients[client])
            if not base_range or not cur_range:
                continue
            narrowed = _narrowed(base_range, cur_range)
            if narrowed and not contract_bumped:
                f.error(
                    f"drift: contract {contract!r} client {client!r} narrowed its support window "
                    f"({base_range.raw!r} -> {cur_range.raw!r}: {narrowed}) without a contract-version "
                    f"bump — breaking change without the required version move"
                )


def _narrowed(base: semver.Range, cur: semver.Range) -> str:
    """Return a human reason if `cur` drops support that `base` granted, else ''."""
    reasons = []
    # Floor raised: versions at/above the old floor but below the new floor lost support.
    if base.floor is not None and cur.floor is not None and cur.floor > base.floor:
        reasons.append(f"floor raised {base.floor} -> {cur.floor}")
    if base.floor is None and cur.floor is not None:
        reasons.append(f"added a floor {cur.floor} (was open-below)")
    # Ceiling lowered: versions below the old ceiling but at/above the new one lost support.
    if base.ceiling is not None and cur.ceiling is not None and cur.ceiling < base.ceiling:
        reasons.append(f"ceiling lowered {base.ceiling} -> {cur.ceiling}")
    if base.ceiling is None and cur.ceiling is not None:
        reasons.append(f"added a ceiling {cur.ceiling} (was open-above)")
    return "; ".join(reasons)


def validate(
    manifest: dict,
    matrix: dict,
    baseline_matrix: dict | None,
    exact_candidate: bool = False,
    reachability_client: tr.APIClient | None = None,
    requirements: dict | None = None,
    ledger_produced_later: bool = False,
    deployment_phase: str = "ga",
    deployment_qualification: dict | None = None,
    promise_history=None,
) -> Findings:
    f = Findings()
    check_structure(manifest, matrix, f)
    check_release_promise(f, promise_history)
    check_image_label_rules(manifest, f)
    # Coherence/drift assume structure held well enough to read; they no-op on missing pieces.
    check_coherence(manifest, matrix, f)
    check_deploy_qualification(manifest, matrix, f, exact_candidate=exact_candidate,
                              deployment_phase=deployment_phase,
                              deployment_qualification=deployment_qualification)
    check_capability_lifecycle(
        matrix, f, _load_json(EXPECTED_GA_MANIFEST_PATH) if EXPECTED_GA_MANIFEST_PATH.is_file() else None)
    if OPERATING_ENVELOPE_PATH.is_file():
        check_operating_envelope(OPERATING_ENVELOPE_PATH.read_text(encoding="utf-8"), f)
    else:
        f.error("operating envelope is missing")
    if requirements is None:
        requirements = _load_json(REQUIREMENTS_PATH)
    check_bound_catalog_pin_coherence(manifest, requirements, f)
    if baseline_matrix is not None:
        check_drift(matrix, baseline_matrix, f)
    if exact_candidate:
        check_exact_candidate(manifest, f, reachability_client, ledger_produced_later)
    return f


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--baseline", default=None,
                    help="git ref to diff against for drift enforcement (e.g. origin/main)")
    ap.add_argument("--no-drift", action="store_true", help="skip drift even if --baseline is given")
    ap.add_argument("--manifest", default=str(MANIFEST_PATH))
    ap.add_argument("--matrix", default=str(MATRIX_PATH))
    ap.add_argument("--requirements", default=str(REQUIREMENTS_PATH))
    ap.add_argument("--exact-candidate", action="store_true",
                    help="reject unpublished/floating/local pins; use for release certification")
    ap.add_argument("--protocol-ledger", choices=("require", "produce"), default="require",
                    help="with --exact-candidate: 'require' (default) needs a bound protocol certification "
                         "ledger; 'produce' is the resolver's protocol_ledger='produce' exemption for runs "
                         "that certify nothing (release-train freeze_only); every other check still applies")
    ap.add_argument("--deployment-phase", choices=("ga", "candidate-precut"), default="ga",
                    help="GA remains strict; candidate-precut requires verified Lambda bill 1/2/5 proof")
    ap.add_argument("--deployment-qualification", type=Path,
                    help="producer-bound deployment qualification bundle; never a skipped gate")
    args = ap.parse_args(argv)

    manifest = _load_yaml(Path(args.manifest))
    matrix = _load_yaml(Path(args.matrix))
    requirements = _load_json(Path(args.requirements))

    baseline_matrix: dict | None = None
    if args.baseline and not args.no_drift:
        baseline_matrix = _load_yaml_at_ref(args.baseline, "compatibility-matrix.yaml")
        if baseline_matrix is None:
            print(f"note: no baseline compatibility-matrix.yaml at {args.baseline!r}; skipping drift")

    reachability_client = None
    if args.exact_candidate:
        if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("GITHUB_TOKEN"):
            reachability_client = tr.GhClient()
        else:
            print(
                "SKIP  trunk-reachability checks unavailable offline "
                "(not running in CI and GITHUB_TOKEN is unset)"
            )
    promise_history = None
    if os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"):
        promise_history = github_trunk_success(tr.GhClient())
    else:
        print("SKIP  release promise producer run history unavailable offline (GITHUB_TOKEN is unset)")
    deployment_proof = None
    if args.deployment_qualification:
        try:
            deployment_proof = dq.verify_bundle(dq.read_json(args.deployment_qualification), manifest,
                                               OPERATING_ENVELOPE_PATH.read_bytes())
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"ERROR deployment qualification bundle refused: {exc}")
            return 1
    f = validate(
        manifest,
        matrix,
        baseline_matrix,
        exact_candidate=args.exact_candidate,
        reachability_client=reachability_client,
        requirements=requirements,
        deployment_phase=args.deployment_phase,
        deployment_qualification=deployment_proof,
        ledger_produced_later=args.protocol_ledger == "produce",
        promise_history=promise_history,
    )
    if args.exact_candidate:
        check_registry_platform_digests(manifest, f)
    evidence_path = REPO_ROOT / "certification" / "conformance-evidence.yaml"
    if Path(args.manifest).resolve() == MANIFEST_PATH.resolve() and evidence_path.exists():
        check_legacy_evidence_pin_coherence(manifest, _load_yaml(evidence_path), f)
    if Path(args.manifest).resolve() == MANIFEST_PATH.resolve():
        check_expected_ga_snapshot_pin(
            manifest, ego.load_json(EXPECTED_GA_MANIFEST_PATH), ego.load_json(EXPECTED_GA_OBSERVATION_PATH), f)

    for w in f.warnings:
        print(f"WARN  {w}")
    for e in f.errors:
        print(f"ERROR {e}")

    if f.ok:
        scope = "structure + coherence" + (" + drift" if baseline_matrix is not None else "")
        print(f"OK    platform manifest + compatibility matrix valid ({scope})")
        return 0
    print(f"\nFAILED: {len(f.errors)} error(s), {len(f.warnings)} warning(s)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
