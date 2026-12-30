#!/usr/bin/env python3
"""Generate a platform-lock.v1 draft and report every field the release must resolve.

The generator deliberately does not invent registry metadata or convert source snapshots into
released artifact identities. It writes the honest partial draft, then exits non-zero when its
worklist is non-empty.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from candidate_prefix import package_collisions
from component_versions import version_map
from image_platforms import image_platform_digests, registry_image_platform_digests, verify_image_platform_digests
from platform_version import CHART_IDENTITY_FIELDS, IMAGED_COMPONENTS, PRERELEASE, artifact_version

from release_facts import (
    CONTENT_DIGEST_FACTS,
    content_digest,
    content_digest_conflicts,
    evidence_reference,
    fixture_reference,
    notes_reference,
)
from sdk_baselines import PUBLISHER, SDK_COMPONENTS, check_component, release_context
import static_bundle

try:
    import yaml
except ImportError as exc:  # pragma: no cover
    raise SystemExit("PyYAML is required: pip install pyyaml") from exc

REPO_ROOT = Path(__file__).resolve().parents[1]
PLATFORM_RELEASE_RE = re.compile(r"^[0-9]{4}\.[0-9]+(?:\.[0-9]+)?(?:-rc\.[0-9]+)?$")
PLACEHOLDER_RE = re.compile(r"(?:tbd|todo|unknown|unresolved|pending)", re.I)
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
LIFECYCLE_STATUSES = {"GA", "Preview", "Experimental", "Excluded"}
RELEASE_LINE_RE = re.compile(r"^([0-9]{4}\.[0-9]+)")


def decision_overrides_path(release: str) -> Path | None:
    """The release line's qualification policy (contracts/<YYYY.N>-qualification-policy.json)."""
    line = RELEASE_LINE_RE.match(release or "")
    return REPO_ROOT / "contracts" / f"{line.group(1)}-qualification-policy.json" if line else None


def out_of_lock_rulings(path: Path | None) -> dict[str, set[str]]:
    """Founder rulings that take named Preview components out of the lock, by ruling id.

    A missing, unreadable or malformed ruling takes nothing out: the component stays fully required.
    """
    try:
        rulings = json.loads(path.read_text(encoding="utf-8"))["rulings"]
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        return {}
    accepted = {}
    for ruling_id, ruling in (rulings.items() if isinstance(rulings, dict) else ()):
        components = ruling.get("out_of_lock_components") if isinstance(ruling, dict) else None
        if ("founder" in str(ruling.get("owner", "")).lower() if isinstance(ruling, dict) else False) \
                and isinstance(components, list) and components \
                and all(isinstance(item, str) and item for item in components):
            accepted[ruling_id] = set(components)
    return accepted


def _ga_target_deployments(matrix: dict[str, Any], name: str) -> list[str]:
    targets = []
    for target, row in ((matrix.get("deploy") or {}).get(name) or {}).items():
        for arch, cell in ((row or {}).get("architectures") or {}).items() if isinstance(row, dict) else ():
            if isinstance(cell, dict) and "ga-target" in (cell.get("status"), cell.get("releaseScope")):
                targets.append(f"{target}/{arch}")
    return targets


def _out_of_lock(name: str, component: dict[str, Any], matrix: dict[str, Any],
                 rulings: dict[str, set[str]], refuse: Any) -> str | None:
    """The ruling that keeps this unpublished Preview component out of the lock, or None.

    Mirrors the Lambda Preview scope (#940): the exemption holds only while the component is
    Preview and the matrix scopes none of its deployments as a GA target. Any refusal leaves the
    component in the lock, where every missing artifact fact is refused as before.
    """
    ruling = component.get("outOfLock")
    if ruling is None:
        return None
    if any(component.get(key) for key in CHART_IDENTITY_FIELDS) or component.get("version") not in (None, PRERELEASE):
        return None
    path = f"$.components.{name}.outOfLock"
    if component.get("lifecycleStatus") != "Preview":
        refuse(f"{path}: only a Preview component can stay out of the lock "
               f"(lifecycleStatus is {component.get('lifecycleStatus')!r})", "DECISION")
        return None
    ga_targets = _ga_target_deployments(matrix, name)
    if ga_targets:
        refuse(f"{path}: the matrix scopes {', '.join(ga_targets)} as ga-target, "
               "so the published chart is required", "DECISION")
        return None
    if name not in rulings.get(str(ruling), set()):
        refuse(f"{path}: {ruling!r} is not a founder ruling in the decision overrides that takes "
               f"{name} out of the lock", "DECISION")
        return None
    return str(ruling)


@dataclass
class Draft:
    lock: dict[str, Any]
    unresolved: list[str] = field(default_factory=list)
    deferred_until_cut: list[str] = field(default_factory=list)


def _load(path: Path) -> dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a YAML mapping")
    return value


def _file_identity(path: Path) -> dict[str, str]:
    return {"path": path.name, "sha256": f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"}


def _artifact_seed(component: dict[str, Any]) -> dict[str, Any] | None:
    coordinate = component.get("artifact")
    image = component.get("image")
    if image:
        return {"kind": "image", "coordinate": str(image).split("@", 1)[0].rsplit(":", 1)[0]}
    bundle = static_bundle.artifact_name(component)
    if bundle:
        repository = str(component.get("repository", "")).removeprefix("https://github.com/")
        return {"kind": static_bundle.KIND, "coordinate": static_bundle.coordinate(repository, bundle)}
    if not coordinate:
        return None
    prefix, _, name = str(coordinate).partition(":")
    kinds = {
        "npm": "npm", "nuget": "nuget", "pypi": "wheel", "oci-chart": "oci-chart",
        "terraform-registry": "terraform", "spec": "spec", "archive": "archive",
    }
    if prefix not in kinds:
        raise ValueError(f"unsupported artifact coordinate prefix {prefix!r}: {coordinate!r}")
    return {"kind": kinds[prefix], "coordinate": name or str(coordinate)}


def _matches_artifact_seed(component: dict[str, Any], kind: str | None, coordinate: Any) -> bool:
    try:
        return _artifact_seed(component) == {"kind": kind, "coordinate": coordinate}
    except ValueError:
        return False


def _compose_executor(component: dict[str, Any], server: dict[str, Any] | None, path: str, refuse,
                      image_inspector) -> dict[str, Any] | None:
    """The product's Compose executor image (ARC v2 B1): the shipped quickstart package runs it beside the server.

    Declared once, as ``components.honua-server.composeExecutor`` {image, digest, architectures, platformDigests,
    artifactSourceRevision}. It is locked as its own explicitly typed ``executor-image`` artifact, digest-pinned
    and bound to the serving image's source revision and version, and never as a second ``image`` row (every
    consumer of the server image keeps its single-image identity)."""
    declared = component.get("composeExecutor")
    if not isinstance(declared, dict):
        refuse(f"{path}: exactly one Compose executor image must be declared as a mapping", "MECHANICAL")
        return None
    image, digest = declared.get("image"), declared.get("digest")
    if not isinstance(image, str) or "@" in image or ":" not in image.rsplit("/", 1)[-1]:
        refuse(f"{path}.image: an immutable per-sha registry tag (repository:tag) is not declared", "AT-CUT")
        return None
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        refuse(f"{path}.digest: immutable registry digest is not declared", "AT-CUT")
        return None
    revision = declared.get("artifactSourceRevision")
    server_revision = (server or {}).get("sourceRevision")
    if not isinstance(revision, str) or not server_revision or revision != server_revision:
        refuse(f"{path}.artifactSourceRevision: {revision!r} is not the serving image's source revision "
               f"{server_revision!r}", "AT-CUT")
        return None
    if not (server or {}).get("version"):
        refuse(f"{path}: the serving image's platform version is not bound", "AT-CUT")
        return None
    if (server or {}).get("kind") != "image" or image.rsplit(":", 1)[0] != server.get("coordinate"):
        # The product publishes its executor in the server's own repository (nightly-compose-executor-<sha7>);
        # an image from any other repository is not the server's executor.
        refuse(f"{path}.image: {image.rsplit(':', 1)[0]!r} is not the serving image's repository "
               f"{(server or {}).get('coordinate')!r}", "AT-CUT")
        return None
    architectures = declared.get("architectures")
    if not architectures:
        refuse(f"{path}.architectures: registry architecture set is not declared", "AT-CUT")
        return None
    row = {"kind": "executor-image", "coordinate": image.rsplit(":", 1)[0], "version": server["version"],
           "sourceRevision": revision, "digest": digest, "architectures": architectures}
    try:
        row["platformDigests"] = image_platform_digests(declared.get("platformDigests"), index_digest=digest,
                                                        architectures=architectures)
        if image_inspector is not None:
            verify_image_platform_digests(row, image_inspector)
    except (TypeError, ValueError) as exc:
        refuse(f"{path}.platformDigests: {exc}", "AT-CUT")
        return None
    return row


def generate(manifest_path: Path, matrix_path: Path, *, image_inspector=None,
             qualification=False, decision_overrides: Path | None = None) -> Draft:
    """Derive a draft; the CLI also requires live registry architecture verification."""
    manifest, matrix = _load(manifest_path), _load(matrix_path)
    release = str(manifest.get("platformRelease", ""))
    rulings = out_of_lock_rulings(decision_overrides or decision_overrides_path(release))
    platform_id = f"honua-{release}" if PLATFORM_RELEASE_RE.fullmatch(release) else None
    # R22: honua-server and the Helm chart carry this version, never their own (Console keeps its bundle's).
    platform_version = artifact_version(release) if platform_id else None
    lock: dict[str, Any] = {
        "lockVersion": "platform-lock.v1",
        "platform": {"id": platform_id, "status": manifest.get("status"), "supportTier": "ga"},
        "sourceInputs": {
            "platformManifest": _file_identity(manifest_path),
            "compatibilityMatrix": _file_identity(matrix_path),
        },
        "components": {},
        "contentDigests": {},
        "fixtures": [],
        "sbom": [],
        "provenance": [],
    }
    unresolved: list[str] = []
    deferred: list[str] = []

    def refuse(message: str, resolution: str) -> None:
        rendered = f"[{resolution}] {message}"
        unresolved.append(rendered)
        if resolution == "AT-CUT":
            deferred.append(rendered)
    if "disasterRecovery" in manifest:
        # Preserve the deployment-owned denominator in the signed lock. Never copy it from evidence.
        lock["disasterRecovery"] = manifest["disasterRecovery"]
    else:
        refuse("$.disasterRecovery: candidate deployment durable-substrate inventory is not declared", "AT-CUT")
    if not platform_id:
        unresolved.append(
            "$.platform.id: platformManifest.platformRelease is absent or not strict "
            "YYYY.N[.P][-rc.N]; refusing to infer the missing identity"
        )
    combined = list((manifest.get("components") or {}).items()) + list((manifest.get("experimental") or {}).items())
    # Join by package coordinate, not the manifest's arbitrary client row name.
    # A repository may publish several packages at different source revisions.
    published_by_component: dict[str, list[dict[str, Any]]] = {name: [] for name, _ in combined}
    # A registry coordinate has exactly one owner across the whole platform. Scoping this to a
    # single component would let two rows claim the same coordinate for two repositories at
    # different versions/hashes, and every such row resolves to one owner on its own.
    coordinate_owner: dict[tuple[str, str], str] = {}
    for client, published in (manifest.get("clientArtifacts") or {}).items():
        path = f"$.clientArtifacts.{client}"
        if not isinstance(published, dict):
            refuse(f"{path}: published identity must be a mapping", "PUBLISH")
            continue
        # An optional row is never verified (verify_client_artifacts) and does not ship, so it is
        # no locked artifact and needs no SDK baseline declaration (resolve_trunk_candidate).
        if published.get("required", True) is False:
            continue
        kind = {"npm": "npm", "pypi": "wheel", "nuget": "nuget"}.get(published.get("ecosystem"))
        identity = {"kind": kind, "coordinate": published.get("package"),
                    "version": published.get("version"), "sourceRevision": published.get("sourceSha")}
        identity["integrity" if kind == "npm" else "sha256"] = published.get(
            "integrity" if kind == "npm" else "digest")
        if not all(identity.values()):
            refuse(f"{path}: incomplete published identity", "PUBLISH")
            continue
        owners = [name for name, component in combined
                  if _matches_artifact_seed(component, kind, identity["coordinate"])]
        repository = published.get("repository")
        if repository:
            repository = repository.removeprefix("https://github.com/")
            repository_owners = [name for name, component in combined
                                 if component.get("repository") == f"https://github.com/{repository}"]
            owners = [name for name in owners if name in repository_owners] if owners else repository_owners
        if len(owners) != 1:
            refuse(f"{path}: published package must resolve to exactly one component repository", "PUBLISH")
            continue
        name = owners[0]
        coordinate_key = (kind, identity["coordinate"])
        claimed = coordinate_owner.get(coordinate_key)
        if claimed is not None:
            owner = f" already owned by $.components.{claimed}" if claimed != name else ""
            refuse(f"{path}: duplicate published package coordinate{owner}", "PUBLISH")
            continue
        coordinate_owner[coordinate_key] = name
        published_by_component[name].append(identity)
    for name, component in combined:
        cpath = f"$.components.{name}"
        if "sourcePinnedOnly" in component and not isinstance(component["sourcePinnedOnly"], bool):
            refuse(f"{cpath}.sourcePinnedOnly: must be a boolean", "MECHANICAL")
        source_pinned = component.get("sourcePinnedOnly") is True
        entry: dict[str, Any] = {
            "source": {"repository": component.get("repository"), "revision": component.get("sha")},
            "contractVersions": {},
            "schemaVersions": {},
            "artifacts": [],
            "artifactIdentityModel": "source-pinned" if source_pinned else "published",
        }
        for group in ("contractVersions", "schemaVersions"):
            if group in component:
                try:
                    entry[group] = version_map(component[group], allow_empty=source_pinned)
                except ValueError as exc:
                    refuse(f"{cpath}.{group}: {exc}", "MECHANICAL")
        if component.get("dbSchema") is not None:
            database = str(component["dbSchema"])
            declared_database = entry["schemaVersions"].get("database")
            if declared_database is not None and declared_database != database:
                refuse(f"{cpath}.schemaVersions.database: conflicts with dbSchema", "MECHANICAL")
            else:
                entry["schemaVersions"]["database"] = database
            if component.get("migrationJournalSha256"):
                entry["migrationJournalSha256"] = component["migrationJournalSha256"]
            else:
                refuse(f"{cpath}.migrationJournalSha256: exact declared migration set is not bound", "AT-CUT")
        artifact_rejected = False
        try:
            seed = _artifact_seed(component)
        except ValueError as exc:
            refuse(f"{cpath}.artifact: {exc}", "DECISION")
            seed = None
            artifact_rejected = True
        out_of_lock = _out_of_lock(name, component, matrix, rulings, refuse)
        if out_of_lock:
            # Recorded, not frozen: the lock names the Preview component, its tested source and the
            # ruling, and carries no artifact identity for it to require.
            entry["artifactIdentityModel"] = "preview-out-of-lock"
            entry["outOfLock"] = {"ruling": out_of_lock}
            seed = None
        if seed:
            entry["artifacts"].append(seed)
        lock["components"][name] = entry
        if name in SDK_COMPONENTS:
            if component.get("serverCompatibility"):
                entry["serverCompatibility"] = component["serverCompatibility"]
        if not component.get("repository"):
            refuse(f"{cpath}.source.repository: not declared by platform manifest", "MECHANICAL")
        lifecycle_status = component.get("lifecycleStatus")
        if lifecycle_status is None and component.get("status") == "experimental":
            lifecycle_status = "Experimental"
        if lifecycle_status in LIFECYCLE_STATUSES:
            entry["lifecycleStatus"] = lifecycle_status
            entry["supportTier"] = lifecycle_status.lower()
        else:
            refuse(f"{cpath}.lifecycleStatus: exact GA/Preview/Experimental/Excluded status is not declared", "DECISION")
        # An explicit empty map is a declaration only for a sourcePinnedOnly component; an absent
        # map, or an empty one anywhere else, is still undeclared.
        if not entry["contractVersions"] and not (source_pinned and "contractVersions" in component):
            resolution = "PUBLISH" if name in {"honua-sdk-dotnet", "honua-sdk-js", "honua-sdk-python"} else "AT-CUT"
            refuse(f"{cpath}.contractVersions: not declared", resolution)
        if not entry["schemaVersions"] and not (source_pinned and "schemaVersions" in component):
            refuse(f"{cpath}.schemaVersions: not declared", "AT-CUT")
        if not seed and not artifact_rejected and not source_pinned and not out_of_lock and not published_by_component[name]:
            refuse(f"{cpath}.artifacts: no artifact coordinate is declared", "DECISION")
        elif seed:
            apath = f"{cpath}.artifacts[0]"
            version = component.get("artifactVersion") or component.get("version")
            # honua-iac may be pinned to an untagged trunk commit between releases (the cloud cells need
            # inputs newer than the last tag); the cut then needs that commit published as a tag.
            resolution = "AT-CUT" if name == "honua-server" else (
                "PUBLISH" if name in {"honua-console", "honua-helm", "honua-iac"} else "DECISION")
            imaged = name in IMAGED_COMPONENTS and seed["kind"] in ("image", "oci-chart")
            if not version or version == PRERELEASE:
                refuse(f"{apath}.version: source snapshot/pre-release is not a released artifact version", resolution)
            elif not imaged:
                seed["version"] = str(version)
            artifact_revision = component.get("artifactSourceRevision")
            if artifact_revision:
                seed["sourceRevision"] = artifact_revision
            published = next((item for item in published_by_component[name]
                              if item["kind"] == seed["kind"] and item["coordinate"] == seed["coordinate"]), {})
            conflicts = [key for key, value in published.items() if key in seed and seed[key] != value]
            component_hash = component.get("artifactSha256")
            if component_hash and published.get("sha256") and component_hash != published["sha256"]:
                conflicts.append("sha256")
            if conflicts:
                refuse(f"$.clientArtifacts.{name}: published identity conflicts with component artifact: "
                       + ", ".join(conflicts), "PUBLISH")
                published = {}
            if seed["kind"] == "npm":
                if published.get("integrity"):
                    seed["integrity"] = published["integrity"]
                    seed["sourceRevision"] = published["sourceRevision"]
                else:
                    refuse(f"{apath}.integrity: npm registry integrity is not declared", "MECHANICAL")
            elif seed["kind"] in ("nuget", "wheel", "terraform", "spec", "archive", static_bundle.KIND):
                digest = component_hash or published.get("sha256")
                if digest and (component.get("artifactSourceRevision") or published.get("sourceRevision")):
                    seed["sha256"] = digest
                    seed["sourceRevision"] = component.get("artifactSourceRevision") or published.get("sourceRevision")
                    if (seed["kind"] == "archive" and "version" in seed
                            and seed["sourceRevision"] != component.get("sha")):
                        # A released archive names the bytes of one commit; a source pin that moved
                        # past it would lock a release the candidate never ran.
                        refuse(f"{apath}.sourceRevision: released archive {seed['version']} is built from "
                               f"{seed['sourceRevision']}, not the pinned commit {component.get('sha')}", "PUBLISH")
                else:
                    refuse(f"{apath}.sha256: package hash is not declared", "PUBLISH" if name == "honua-sdk-dotnet" else "MECHANICAL")
            elif seed["kind"] in ("image", "oci-chart"):
                digest = component.get("digest")
                if isinstance(digest, str) and digest.startswith("sha256:"):
                    seed["digest"] = digest
                else:
                    refuse(f"{apath}.digest: immutable registry digest is not declared", "PUBLISH")
                if component.get("architectures"):
                    seed["architectures"] = component["architectures"]
                else:
                    refuse(f"{apath}.architectures: registry architecture set is not declared", "AT-CUT" if name == "honua-server" else "PUBLISH")
                if seed["kind"] == "image":
                    try:
                        seed["platformDigests"] = image_platform_digests(
                            component.get("platformDigests"),
                            index_digest=component.get("digest"),
                            architectures=component.get("architectures"),
                        )
                        if image_inspector is not None:
                            verify_image_platform_digests(seed, image_inspector)
                    except (TypeError, ValueError) as exc:
                        seed.pop("platformDigests", None)
                        refuse(f"{apath}.platformDigests: {exc}", "AT-CUT")
                else:
                    package_sha = component.get("artifactSha256")
                    if isinstance(package_sha, str) and package_sha.startswith("sha256:"):
                        seed["sha256"] = package_sha
                    else:
                        refuse(f"{apath}.sha256: pulled chart package checksum is not declared", "PUBLISH")

            if "sourceRevision" not in seed:
                if name == "honua-server":
                    resolution = "AT-CUT"
                elif name in {"honua-console", "honua-sdk-dotnet", "honua-iac", "honua-helm"}:
                    resolution = "PUBLISH"
                else:
                    resolution = "MECHANICAL"
                refuse(f"{apath}.sourceRevision: registry provenance must bind the artifact to its source revision", resolution)
            if imaged and version and version != PRERELEASE:
                # The platform version names these exact bytes, so it is accepted only beside them.
                bound = ("digest", "sourceRevision", "platformDigests" if seed["kind"] == "image" else "sha256")
                missing = [key for key in bound if key not in seed]
                if str(version) != platform_version:
                    refuse(f"{apath}.version: {version!r} is not the lock's platform version "
                           f"{platform_version!r}; {name} takes the platform version (R22)", "MECHANICAL")
                elif missing:
                    refuse(f"{apath}.version: platform version {platform_version} is accepted only when "
                           f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} bound", resolution)
                else:
                    seed["version"] = platform_version

        if name == PUBLISHER and "composeExecutor" in component:
            executor = _compose_executor(component, seed, f"{cpath}.composeExecutor", refuse, image_inspector)
            if executor:
                entry["artifacts"].append(executor)
        for published in published_by_component[name]:
            if not seed or (published["kind"], published["coordinate"]) != (seed["kind"], seed["coordinate"]):
                entry["artifacts"].append(published)
        if name == PUBLISHER:
            if not component.get("releaseVersion"):
                refuse(f"{cpath}.releaseVersion: the version label baked into the candidate image is not declared",
                       "MECHANICAL")
            for field in ("releaseVersion", "publicationHistory"):
                if component.get(field):
                    entry[field] = component[field]
            # The first-release floor names the server that ships; a releaseVersion beside a
            # differently versioned (or unversioned) image would name a server nobody can install.
            released = {artifact.get("version") for artifact in entry["artifacts"]}
            if entry.get("releaseVersion") and entry["releaseVersion"] not in released:
                refuse(f"{cpath}.releaseVersion: {entry.pop('releaseVersion')!r} is not the version of a "
                       "locked honua-server artifact", "MECHANICAL")
        for client, blocker in (component.get("pendingPublishedClients") or {}).items():
            refuse(f"{cpath}.artifacts[{client}]: published package coordinate is pending {blocker}", "PUBLISH")

    # SDK floors are checked once every component is built: the first-release floor is the lock's
    # platform version (R22) and must be a locked honua-server artifact's version, so component
    # order must never decide whether a floor resolves.
    release_ctx = release_context(lock)
    for name in SDK_COMPONENTS:
        if name in lock["components"]:
            try:
                check_component(lock["components"][name], release_ctx)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                refuse(f"$.components.{name}.serverCompatibility: {exc}", "PUBLISH")

    # The matrix is consumed for contract coherence, but it does not manufacture missing versions.
    for contract, body in (matrix.get("contracts") or {}).items():
        expected = str((body or {}).get("version", ""))
        if expected and not any(
            (component.get("contractVersions") or {}).get(contract) == expected
            for component in lock["components"].values()
        ):
            unresolved.append(f"$.components: compatibility contract {contract!r} version {expected!r} has no component declaration")
    _installer(manifest, lock, refuse)
    _release_facts(manifest, lock, refuse, qualification=qualification)
    return Draft(lock=lock, unresolved=unresolved, deferred_until_cut=deferred)


INSTALLER_PACKAGE_FIELDS = ("url", "manifestSha256", "templateSha256")


def _installer_package_entry(mapping: Any, path: str, refuse: Any) -> dict[str, Any] | None:
    if not isinstance(mapping, dict) or any(not mapping.get(key) for key in INSTALLER_PACKAGE_FIELDS):
        refuse(f"{path}: url, manifestSha256 and templateSha256 are required", "MECHANICAL")
        return None
    return {key: mapping[key] for key in INSTALLER_PACKAGE_FIELDS}


def _installer(manifest: dict[str, Any], lock: dict[str, Any], refuse: Any) -> None:
    """The installer commit, customer package and optional qualification package.

    Pending values stay pending until the freeze publishes them; release promise v2 treats a
    pending value as unbound, so admission refuses it.
    """
    installer = manifest.get("installer")
    if not isinstance(installer, dict) or not str(installer.get("sha", "")).strip():
        refuse("$.installer: the installer commit and candidate package are not declared", "MECHANICAL")
        return
    package = _installer_package_entry(installer.get("package"), "$.installer.package", refuse)
    if package is None:
        return
    entry: dict[str, Any] = {"revision": installer["sha"], "package": package}
    lock["installer"] = entry
    if "qualificationPackage" not in installer:
        return
    qualification = _installer_package_entry(
        installer.get("qualificationPackage"), "$.installer.qualificationPackage", refuse
    )
    if qualification is None:
        return
    for key in package_collisions(package, qualification):
        refuse(f"$.installer.qualificationPackage.{key}: must differ from installer.package.{key}", "MECHANICAL")
    entry["qualificationPackage"] = qualification


POST_GATE_FIELDS = frozenset({"sbom", "provenance", "notes"})


def pending(field: str) -> dict:
    return {"status": "post-gate pending", "field": field}


def _release_facts(manifest: dict[str, Any], lock: dict[str, Any], refuse: Any, *, qualification=False) -> None:
    """Consume the declared release-level facts; refuse every fact that is absent or mutable.

    These are the parts of the candidate identity that no component owns. They are declared by
    `platformLockEvidence` in the frozen platform manifest so that a reviewer, the generator and
    candidate binding all read the same bytes; nothing here is inferred from the release label.
    """
    evidence = manifest.get("platformLockEvidence")
    if evidence is not None and not isinstance(evidence, dict):
        refuse("$.platformLockEvidence: release-level declarations must be a mapping", "AT-CUT")
        evidence = {}
    evidence = evidence or {}

    declared_digests = evidence.get("contentDigests") or {}
    if not isinstance(declared_digests, dict):
        refuse("$.contentDigests: declarations must be a mapping of content digests", "AT-CUT")
        declared_digests = {}
    for name, description in CONTENT_DIGEST_FACTS:
        if name not in declared_digests:
            refuse(f"$.contentDigests.{name}: {description} is not declared", "AT-CUT")
            continue
        try:
            digest, _ = content_digest(declared_digests[name])
        except (ValueError, TypeError) as exc:
            refuse(f"$.contentDigests.{name}: {exc}", "AT-CUT")
            continue
        lock["contentDigests"][name] = digest
    for name in sorted(set(declared_digests) - {key for key, _ in CONTENT_DIGEST_FACTS}):
        refuse(f"$.contentDigests.{name}: the lock schema declares no such content digest", "AT-CUT")
    # One standard, one identity: the lock copies component artifacts and content digests from
    # independent manifest fields, so a disagreement would sign two identities for the same bytes.
    for name, message in content_digest_conflicts(manifest):
        refuse(message, "MECHANICAL")
        lock["contentDigests"].pop(name, None)

    declared_fixtures = evidence.get("fixtures") or []
    if not isinstance(declared_fixtures, list):
        refuse("$.fixtures: fixture declarations must be a list", "AT-CUT")
        declared_fixtures = []
    seen: set[tuple[str, str]] = set()
    for index, declaration in enumerate(declared_fixtures):
        try:
            reference = fixture_reference(declaration)
        except (ValueError, TypeError) as exc:
            refuse(f"$.fixtures[{index}]: {exc}", "AT-CUT")
            continue
        key = (reference["repository"], reference.get("path", ""))
        if key in seen:
            refuse(f"$.fixtures[{index}]: duplicate fixture source declaration", "AT-CUT")
            continue
        seen.add(key)
        lock["fixtures"].append(reference)
    if qualification and "fixtures" not in evidence:
        lock["fixtures"] = pending("fixtures")
    elif not lock["fixtures"]:
        refuse("$.fixtures: fixture repository revisions are not declared", "AT-CUT")

    if qualification:
        # This draft cannot pass the release-lock schema or the signing binder. Gates
        # qualify these exact bytes; only mint replaces these explicit pending facts.
        for field in POST_GATE_FIELDS:
            lock[field] = pending(field)
        return

    # Mechanical binding: every reference names a locked component, and every component whose
    # artifacts the candidate publishes is covered. This is what can be checked from the frozen
    # inputs alone; it does not assert that the referenced document describes those exact bytes.
    published = {name for name, entry in lock["components"].items() if entry["artifacts"]}
    # Founder ruling sdk-attestation-exception-2026-10-27: a component whose every artifact is
    # an exactly ruled, already-published pin may ship without publisher SBOM/provenance; the
    # post-gate collector discloses each one. Any other bytes, a re-pin included, need coverage.
    from attestation_exceptions import excepted_components, load as load_exceptions
    published -= excepted_components(lock["components"], load_exceptions())
    for field, description in (("sbom", "SBOM"), ("provenance", "provenance")):
        declarations = evidence.get(field) or []
        if not isinstance(declarations, list):
            refuse(f"$.{field}: {description} declarations must be a list", "AT-CUT")
            declarations = []
        for index, declaration in enumerate(declarations):
            try:
                reference = evidence_reference(declaration)
            except (ValueError, TypeError) as exc:
                refuse(f"$.{field}[{index}]: {exc}", "AT-CUT")
                continue
            if reference["component"] not in lock["components"]:
                refuse(f"$.{field}[{index}]: names {reference['component']!r}, which is not a "
                       "component of this candidate", "MECHANICAL")
                continue
            lock[field].append(reference)
        if not lock[field]:
            refuse(f"$.{field}: immutable {description} references and hashes are not declared", "AT-CUT")
            continue
        uncovered = sorted(published - {reference["component"] for reference in lock[field]})
        if uncovered:
            refuse(f"$.{field}: no {description} reference covers the candidate artifacts of "
                   + ", ".join(uncovered), "AT-CUT")

    declared_notes = evidence.get("notes")
    if declared_notes is None:
        artifacts = manifest.get("artifacts")
        declared_notes = artifacts.get("releaseNotes") if isinstance(artifacts, dict) else None
    if isinstance(declared_notes, str) and PLACEHOLDER_RE.fullmatch(declared_notes.strip()):
        declared_notes = None  # a placeholder is an absent declaration, never a reference
    if declared_notes is None:
        refuse("$.notes: immutable release-notes content/reference is not declared", "AT-CUT")
        return
    try:
        lock["notes"] = notes_reference(declared_notes)
    except (ValueError, TypeError) as exc:
        refuse(f"$.notes: {exc}", "AT-CUT")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, default=REPO_ROOT / "platform-manifest.yaml")
    parser.add_argument("--matrix", type=Path, default=REPO_ROOT / "compatibility-matrix.yaml")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / "platform-lock.v1.draft.yaml")
    parser.add_argument("--qualification", action="store_true",
                        help="unsigned nightly draft with explicit post-gate pending fields")
    args = parser.parse_args(argv)
    try:
        draft = generate(args.manifest, args.matrix, image_inspector=registry_image_platform_digests,
                         qualification=args.qualification)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"ERROR: cannot generate lock draft: {exc}", file=sys.stderr)
        return 2
    if args.qualification:
        from platform_lock_bundle import canonical_bytes
        args.output.write_bytes(canonical_bytes(draft.lock))
    else:
        args.output.write_text(yaml.safe_dump(draft.lock, sort_keys=False), encoding="utf-8")
    if draft.unresolved:
        print(f"BLOCKED: wrote {args.output}; {len(draft.unresolved)} release field(s) remain unresolved:", file=sys.stderr)
        if draft.deferred_until_cut:
            print(f"AT-CUT: {len(draft.deferred_until_cut)} deferred field(s) still block signing", file=sys.stderr)
        for item in draft.unresolved:
            print(f"- {item}", file=sys.stderr)
        return 1
    print(f"PASS: wrote draft {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
