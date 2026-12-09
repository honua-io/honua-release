#!/usr/bin/env python3
"""Bind a complete candidate lock to train inputs and derive its customer records.

This does not manufacture missing registry facts or assert certification. The train
attests the canonical lock only after this command succeeds. Promotion verifies that
attestation and checks these deterministic derivatives before publishing them.
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path

import yaml

from generate_compatibility_table import render
from generate_bom import _purl
from generate_platform_lock import generate
from image_platforms import registry_image_platform_digests
from platform_version import stamp_errors
from release_inspect import canonical_digest
from validate_platform_lock import load_lock, validate


def canonical_bytes(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def bind_post_gate(lock: dict, manifest: Path, matrix: Path, label: str, directory: Path, *,
                   image_inspector=registry_image_platform_digests) -> None:
    """Verify the retained nightly transformation after the caller verifies its signature.

    Manual freeze requires a complete release lock. A nightly retains its unsigned
    qualification draft, original green report and reachable notes/evidence bytes.
    """
    from mint_nightly_lock import (failures, evidence_failures, regenerate_post_gate,
                                   verify_reference_bundle, declared_manifest, attach_post_gate)
    from fixture_revisions import declare
    from candidate_binding import _sha256
    import tempfile
    frozen_path = directory / 'qualification-lock.json'
    frozen = load_lock(frozen_path)
    report = json.loads((directory / 'qualification-gate-report.json').read_bytes())
    if report.get('platform_label') != label:
        raise ValueError('qualification report label differs from the lock')
    errors = failures(report) + evidence_failures(report, 'sha256:' + _sha256(frozen_path))
    if errors:
        raise ValueError('; '.join(errors))
    evidence = json.loads((directory / 'post-gate-references.json').read_bytes())
    if canonical_bytes(evidence.get('candidate')) != canonical_bytes(report.get('candidate')):
        raise ValueError('post-gate references belong to another candidate or run')
    qualification_manifest = directory / 'qualification-inputs' / manifest.name
    if not qualification_manifest.exists():
        raise ValueError('missing retained qualification manifest')
    for path in (qualification_manifest, matrix):
        pin = report['candidate']['artifacts'].get(path.name) or {}
        if pin.get('sha256') != _sha256(path) or pin.get('size') != path.stat().st_size:
            raise ValueError('qualification report is not bound to its retained inputs')
    bind_qualification(frozen, qualification_manifest, matrix, label, image_inspector=image_inspector)
    if frozen_path.read_bytes() != canonical_bytes(frozen):
        raise ValueError('qualification lock must use canonical bytes')
    retained = json.loads((directory / 'fixture-revisions.json').read_bytes())
    fixtures = declare(retained['records'], run_id=report['candidate']['train']['runId'])
    if canonical_bytes(fixtures) != canonical_bytes(retained['fixtures']):
        raise ValueError('retained fixture declaration differs from gate records')
    with tempfile.TemporaryDirectory(prefix='verify-derived-manifest-') as scratch:
        source = declared_manifest(qualification_manifest, fixtures, Path(scratch))
        source = attach_post_gate(source, evidence['references'], report['evidenceDeclarations'], Path(scratch))
        if source.read_bytes() != manifest.read_bytes():
            raise ValueError('shipped manifest changed facts outside post-gate declarations')
    regenerated = regenerate_post_gate(manifest, matrix, frozen, evidence['references'])
    if canonical_bytes(lock) != canonical_bytes(regenerated.lock):
        raise ValueError('signed lock differs from its post-gate regeneration')
    bind(lock, manifest, matrix, label, image_inspector=image_inspector)
    verify_reference_bundle(evidence, directory / 'release-notes.bundle', qualification_manifest, matrix, report)


def bind_qualification(lock: dict, manifest: Path, matrix: Path, label: str, *,
                       image_inspector=registry_image_platform_digests) -> None:
    """Check an unsigned draft exactly; this never authorizes release signing."""
    draft = generate(manifest, matrix, qualification=True, image_inspector=image_inspector)
    if draft.unresolved:
        raise ValueError('unresolved qualification facts: ' + '; '.join(draft.unresolved))
    if draft.lock['platform']['status'] != 'rc' or draft.lock['platform']['id'] != f'honua-{label}':
        raise ValueError('qualification platform label/status differs from candidate')
    if canonical_bytes(lock) != canonical_bytes(draft.lock):
        raise ValueError('qualification lock differs from frozen inputs')


def _declared(expected, actual, path: str) -> None:
    """Match every declared input fact; absent facts must be supplied by the lock."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            raise ValueError(f"{path}: expected a mapping")
        for key, value in expected.items():
            _declared(value, actual.get(key), f"{path}.{key}")
    elif isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            raise ValueError(f"{path}: artifact denominator differs from manifest")
        for index, value in enumerate(expected):
            _declared(value, actual[index], f"{path}[{index}]")
    elif expected is not None and actual != expected:
        raise ValueError(f"{path}: lock differs from frozen input ({actual!r} != {expected!r})")


def bind(lock: dict, manifest: Path, matrix: Path, label: str, *,
         image_inspector=registry_image_platform_digests) -> None:
    errors = validate(lock).errors
    if errors:
        raise ValueError("; ".join(errors))
    if lock["platform"]["status"] != "rc":
        raise ValueError("candidate lock must have rc status")
    if lock["platform"]["id"] != f"honua-{label}":
        raise ValueError("platform label differs from atomic candidate identity")
    # R22: an imaged row's artifactVersion and plain version must both be the label's platform
    # version. The generator reads only one of them, so a disagreeing plain version is refused here.
    stamp = stamp_errors(yaml.safe_load(manifest.read_text(encoding="utf-8")) or {})
    if stamp:
        raise ValueError("; ".join(stamp))
    # Per-architecture image identities are signed with the lock, so they are checked against
    # the immutable registry index here, independent of any earlier step in the freeze job.
    draft = generate(manifest, matrix, image_inspector=image_inspector)
    for refusal in draft.unresolved:
        fact = refusal.partition("] ")[2] or refusal
        # SBOM/provenance refusals are fatal here: the freeze job attests the lock straight after
        # this call, so evidence that is undeclared, mutable, or not bound to the candidate's own
        # components must never reach a signature.
        if (
            "published package coordinate is pending" in refusal
            or "$.clientArtifacts." in refusal
            or fact.startswith(("$.sbom", "$.provenance"))
            or ".contractVersions:" in fact
            or ".schemaVersions" in fact
            or ".platformDigests:" in fact
            # An unstamped or non-platform artifact version is a refusal the generator already
            # made. Ignoring it let a hand-authored lock add any schema-valid version (R22).
            or (".artifacts[" in fact and ".version:" in fact)
            or ".releaseVersion:" in fact
            # The Compose executor the shipped package runs (ARC v2 B1) is signed with the server: a missing or
            # mismatched declaration never reaches a signature.
            or ".composeExecutor" in fact
            or ".studio:" in fact
            or fact.startswith("$.installer")
        ):
            raise ValueError(refusal)
    _declared(draft.lock["sourceInputs"], lock["sourceInputs"], "sourceInputs")
    _declared(draft.lock["platform"], lock["platform"], "platform")
    # Release-level facts are part of the same atomic identity as the components, so they are
    # compared for equality, not containment: a lock may not add a content digest, fixture
    # revision, SBOM/provenance reference or release-notes reference that the reviewed frozen
    # inputs never declared, and it may not drop one they did.
    for field in ("installer", "contentDigests", "fixtures", "sbom", "provenance", "notes"):
        expected = draft.lock.get(field)
        if expected is None:
            raise ValueError(f"{field}: frozen inputs declare no {field}; the lock cannot introduce one")
        if lock.get(field) != expected:
            raise ValueError(f"{field}: lock differs from frozen input")
    if set(lock["components"]) != set(draft.lock["components"]):
        raise ValueError("component denominator differs from frozen manifest")
    matched = set()
    for name, expected in draft.lock["components"].items():
        for group in ("contractVersions", "schemaVersions"):
            if lock["components"][name].get(group) != expected[group]:
                raise ValueError(f"components.{name}.{group}: lock differs from frozen input")
        actual_component = lock["components"][name]
        _declared({k: v for k, v in expected.items() if k != "artifacts"},
                  actual_component, f"components.{name}")
        if "releaseVersion" not in expected and actual_component.get("releaseVersion") is not None:
            raise ValueError(
                f"components.{name}.releaseVersion: lock adds a release version the frozen inputs do not release")
        artifacts = actual_component["artifacts"]
        if len(artifacts) < len(expected["artifacts"]):
            raise ValueError(f"{name}: artifact denominator differs from manifest")
        for index, artifact in enumerate(expected["artifacts"]):
            _declared(artifact, artifacts[index], f"components.{name}.artifacts[{index}]")
            if "version" not in artifact and "version" in artifacts[index]:
                raise ValueError(
                    f"components.{name}.artifacts[{index}].version: lock adds a version the frozen "
                    "inputs do not release")
            matched.add((name, index))
    # clientArtifacts is the registry-verification denominator. It can include a
    # second package from the same component (notably @honua/mcp-server). Joining
    # only the component's primary artifact silently dropped those bytes before.
    inputs = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    for client, published in (inputs.get("clientArtifacts") or {}).items():
        kind = {"npm": "npm", "pypi": "wheel", "nuget": "nuget"}.get(published.get("ecosystem"))
        expected = {"kind": kind, "coordinate": published.get("package"),
                    "version": published.get("version"), "sourceRevision": published.get("sourceSha")}
        hash_key = "integrity" if kind == "npm" else "sha256"
        expected[hash_key] = published.get("integrity" if kind == "npm" else "digest")
        if not all(expected.values()):
            raise ValueError(f"clientArtifacts.{client}: incomplete published identity")
        matches = [(name, index) for name, component in lock["components"].items()
                   for index, artifact in enumerate(component["artifacts"])
                   if all(artifact.get(key) == value for key, value in expected.items())]
        if len(matches) != 1:
            raise ValueError(f"clientArtifacts.{client}: must resolve to exactly one identical lock artifact")
        matched.update(matches)
    for name, component in lock["components"].items():
        for index, _ in enumerate(component["artifacts"]):
            if (name, index) not in matched:
                raise ValueError(f"{name}.artifacts[{index}]: artifact is not declared by frozen inputs")
    # The operator allows source-only identities for these two experimental apps.
    # A missing SDK/image cannot silently become a source-only release component.
    for name, component in lock["components"].items():
        if component["artifactIdentityModel"] == "source-pinned" and (
            name not in {"honua-mobile", "honua-field"}
            or component["lifecycleStatus"] != "Experimental"
        ):
            raise ValueError(f"{name}: no operator-approved source-only identity")


def build_bom(lock: dict) -> dict:
    """One BOM entry per locked artifact, preserving artifact and source-head identities."""
    digest = canonical_digest(lock)
    entries = []
    for name, component in sorted(lock["components"].items()):
        for index, artifact in enumerate(component["artifacts"]):
            props = {
                "honua:coordinate": artifact["coordinate"],
                "honua:artifactSourceRevision": artifact["sourceRevision"],
                "honua:componentSourceRevision": component["source"]["revision"],
                "honua:repository": component["source"]["repository"],
                "honua:lifecycleStatus": component["lifecycleStatus"],
                "honua:supportTier": component["supportTier"],
            }
            for key in ("digest", "integrity", "architectures", "platformDigests"):
                if key in artifact:
                    value = artifact[key]
                    props[f"honua:{key}"] = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
            for group in ("contractVersions", "schemaVersions"):
                for key, value in component[group].items():
                    props[f"honua:{group}:{key}"] = value
            entry = {"type": "container" if artifact["kind"] == "image" else "library",
                     "name": name, "version": artifact["version"],
                     "bom-ref": f"{digest}/{name}/{index}",
                     "properties": [{"name": key, "value": value} for key, value in sorted(props.items())]}
            hashes = []
            if "sha256" in artifact or "digest" in artifact:
                hashes.append({"alg": "SHA-256", "content": artifact.get("sha256", artifact.get("digest")).split(":", 1)[1]})
            if "integrity" in artifact:
                raw = base64.b64decode(artifact["integrity"].removeprefix("sha512-"), validate=True)
                if len(raw) != 64:
                    raise ValueError(f"{name}: SHA-512 integrity must contain exactly 64 bytes")
                hashes.append({"alg": "SHA-512", "content": raw.hex()})
            if hashes:
                entry["hashes"] = hashes
            ecosystem = {"npm": "npm", "nuget": "nuget", "wheel": "pypi"}.get(artifact["kind"])
            if ecosystem:
                entry["purl"] = _purl(f"{ecosystem}:{artifact['coordinate']}", artifact["version"])
            entries.append(entry)
    return {
        "bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
        "metadata": {"component": {"type": "application", "name": "honua-platform",
                                    "version": lock["platform"]["id"], "bom-ref": digest},
                     "properties": [{"name": "honua:platformLockDigest", "value": digest}]},
        "components": entries,
    }


def build_ledger(lock: dict) -> dict:
    digest = canonical_digest(lock)
    return {
        "ledgerVersion": "compatibility-ledger.v1",
        "platformLocks": {digest: {"platformLock": lock, "releaseArtifacts": [
            {"component": name, "artifactIndex": index}
            for name, component in sorted(lock["components"].items())
            for index, _ in enumerate(component["artifacts"])
        ], "certifications": []}},
        "componentReleases": {name: [digest] for name in sorted(lock["components"])},
        "artifactReceipts": [], "clientServerCertifications": [], "upgradeEdges": [],
        "experimentalExclusions": [
            {"lockDigest": digest, "component": name,
             "reason": f"Locked lifecycle: {component['lifecycleStatus']}"}
            for name, component in sorted(lock["components"].items())
            if component["lifecycleStatus"] in {"Experimental", "Excluded"}
        ] + [
            {"lockDigest": digest, "component": name,
             "reason": f"Preview, out of the lock under ruling {component['outOfLock']['ruling']}"}
            for name, component in sorted(lock["components"].items())
            if component.get("artifactIdentityModel") == "preview-out-of-lock"
        ],
    }


def bundle_files(lock: dict) -> dict[str, bytes]:
    files = {
        "compose.licensing-disabled.yml": b"services:\n  honua:\n    environment:\n      Licensing__Mode: Disabled\n",
        "INSTALL-2026.1.md": (Path(__file__).resolve().parents[1] / "docs/INSTALL-2026.1.md").read_bytes(),
        "platform-lock.json": canonical_bytes(lock),
        "bom.cdx.json": canonical_bytes(build_bom(lock)),
        "compatibility-ledger.v1.json": canonical_bytes(build_ledger(lock)),
        "SDK-SERVER-COMPATIBILITY.md": render(lock).encode("utf-8"),
        # Site publication can copy this record; no parallel manifest interpretation.
        "platform-release.v1.json": canonical_bytes({
            "platform": lock["platform"], "lockDigest": canonical_digest(lock),
            "components": lock["components"], "notes": lock["notes"],
            "licensing": {"mode": "disabled", "allCatalogEntitlementsActive": True,
                          "editionGating": False, "capacityMetering": False},
        }),
    }
    if not str(lock["platform"]["id"]).startswith("honua-2026.1"):
        files.pop("compose.licensing-disabled.yml")
        files.pop("INSTALL-2026.1.md")
        publication = json.loads(files["platform-release.v1.json"])
        publication.pop("licensing")
        files["platform-release.v1.json"] = canonical_bytes(publication)
    return files


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock", type=Path)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--qualification", action="store_true", help="check unsigned qualification draft only")
    parser.add_argument("--check", action="store_true", help="verify frozen bytes and all derivatives without rewriting")
    args = parser.parse_args(argv)
    try:
        lock = load_lock(args.lock)
        if args.qualification:
            bind_qualification(lock, args.manifest, args.matrix, args.label)
        elif args.check and (args.lock.parent / 'post-gate-references.json').exists():
            bind_post_gate(lock, args.manifest, args.matrix, args.label, args.lock.parent)
        else:
            bind(lock, args.manifest, args.matrix, args.label)
        files = ({"platform-lock.json": canonical_bytes(lock),
                  "bom.cdx.json": canonical_bytes(build_bom(lock))}
                 if args.qualification else bundle_files(lock))
        if args.check:
            for name, expected in files.items():
                if (args.out_dir / name).read_bytes() != expected:
                    raise ValueError(f"{name}: bytes differ from the atomic lock")
        else:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            # Refuse replacement: reruns may reproduce an identity, never move it.
            for name, expected in files.items():
                path = args.out_dir / name
                if path.exists() and path.read_bytes() != expected:
                    raise ValueError(f"{path}: refusing to overwrite a different candidate")
            for name, expected in files.items():
                path = args.out_dir / name
                if not path.exists():
                    with path.open("xb") as stream:
                        stream.write(expected)
        print(f"PASS: bound candidate {lock['platform']['id']} {canonical_digest(lock)}")
        return 0
    except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
