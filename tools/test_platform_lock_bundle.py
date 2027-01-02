"""Independent artifact identity expectations and fail-closed train boundary tests."""
import base64
import copy
import hashlib
import json
import subprocess
import sys
import os
from pathlib import Path

import pytest
import yaml

import platform_lock_bundle as bundle
import release_inspect
from test_platform_lock import valid_lock, INSTALLER, REVISION
from validate_platform_lock import FLOATING_TAGS

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def candidate(tmp_path):
    lock = valid_lock()
    # The bytes and expected digests are external to the BOM implementation.
    data = b"a fixture of published package bytes\n"
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
    manifest = {"platformRelease": "2026.1-rc.1", "status": "rc", "components": {}, "installer": INSTALLER,
                # The frozen inputs declare the release-level facts too; binding compares them.
                "platformLockEvidence": {
                    "contentDigests": {
                        name: {"repository": "https://github.com/honua-io/geospatial-mcp",
                               "revision": REVISION, "path": f"content/{name}.json",
                               "sha256": digest}
                        for name, digest in lock["contentDigests"].items()
                    },
                    "fixtures": lock["fixtures"],
                    "sbom": lock["sbom"],
                    "provenance": lock["provenance"],
                    "notes": {"repository": "https://github.com/honua-io/honua-release",
                              "revision": REVISION, "path": "release-notes/2026.1.md",
                              "sha256": lock["notes"].rsplit("#", 1)[1]},
                }}
    for name, comp in lock["components"].items():
        comp["contractVersions"] = {"admin": "v1"}
        comp["schemaVersions"] = {"metadata": "2.0.0-alpha.1"}
        comp["artifactIdentityModel"] = "published"
        comp["artifacts"] = [{"kind": "npm", "coordinate": f"@honua/{name}",
                              "version": "1.2.3", "sourceRevision": "c" * 40,
                              "integrity": integrity}]
        # SDK baseline declarations describe the published artifact revision.
        if "serverCompatibility" in comp:
            declaration = copy.deepcopy(comp["serverCompatibility"]["declarations"][0])
            declaration["revision"] = "c" * 40
            comp["serverCompatibility"]["declarations"] = [declaration]
        manifest["components"][name] = {
            "repository": comp["source"]["repository"], "sha": REVISION,
            "lifecycleStatus": "GA", "artifact": f"npm:@honua/{name}", "version": "1.2.3",
            "artifactSourceRevision": "c" * 40,
            "contractVersions": comp["contractVersions"],
            "schemaVersions": comp["schemaVersions"],
            "serverCompatibility": comp.get("serverCompatibility"),
        }
    manifest["clientArtifacts"] = {
        name: {"ecosystem": "npm", "package": f"@honua/{name}", "version": "1.2.3",
               "integrity": integrity, "sourceSha": "c" * 40,
               "repository": comp["source"]["repository"]}
        for name, comp in lock["components"].items()
    }
    paths = [tmp_path / "manifest.yaml", tmp_path / "matrix.yaml"]
    paths[0].write_text(yaml.safe_dump(manifest))
    paths[1].write_text("contracts: {}\n")
    lock["sourceInputs"] = {
        key: {"path": path.name, "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()}
        for key, path in zip(("platformManifest", "compatibilityMatrix"), paths)
    }
    return lock, paths, data


def test_bundle_keeps_published_identity_independent_of_source_head(candidate, tmp_path):
    lock, paths, data = candidate
    bundle.bind(lock, *paths, "2026.1-rc.1")
    bom = bundle.build_bom(lock)
    entry = next(c for c in bom["components"] if c["name"] == "sdk")
    assert entry["version"] == "1.2.3"
    assert entry["purl"] == "pkg:npm/%40honua/sdk@1.2.3"
    assert entry["hashes"] == [{"alg": "SHA-512", "content": hashlib.sha512(data).hexdigest()}]
    props = {p["name"]: p["value"] for p in entry["properties"]}
    assert props["honua:artifactSourceRevision"] == "c" * 40
    assert props["honua:componentSourceRevision"] == "a" * 40
    assert props["honua:coordinate"] == "@honua/sdk"
    assert props["honua:lifecycleStatus"] == "GA"
    expected_digest = "sha256:" + hashlib.sha256(json.dumps(
        lock, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    assert bom["metadata"]["component"]["version"] == "honua-2026.1-rc.1"
    assert bom["metadata"]["component"]["bom-ref"] == expected_digest
    files = bundle.bundle_files(lock)
    assert yaml.safe_load(files["compose.licensing-disabled.yml"])["services"]["honua"]["environment"] == {
        "Licensing__Mode": "Disabled"}
    assert json.loads(files["platform-release.v1.json"])["licensing"] == {
        "mode": "disabled", "allCatalogEntitlementsActive": True,
        "editionGating": False, "capacityMetering": False}
    assert b"serving-unit bands are neither measured nor enforced" in files["INSTALL-2026.1.md"]

    assert files["platform-lock.json"] == json.dumps(lock, sort_keys=True, separators=(",", ":")).encode()
    assert json.loads(files["platform-release.v1.json"])["lockDigest"] == expected_digest
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_bytes(files["compatibility-ledger.v1.json"])
    ledger = release_inspect.load_ledger(ledger_path)
    assert ledger["platformLocks"][expected_digest]["releaseArtifacts"] == [
        {"component": name, "artifactIndex": 0} for name in sorted(lock["components"])]
    assert ledger["platformLocks"][expected_digest]["certifications"] == []
    assert not release_inspect.inspect(lock, ledger)["certified"]


@pytest.mark.parametrize("mutation,reason", [
    (lambda lock: lock["platform"].update(id="honua-2026.1-rc.2"), "platform label"),
    (lambda lock: lock["platform"].update(status="draft"), "rc status"),
    (lambda lock: lock["components"].pop("sdk"), "denominator"),
    (lambda lock: lock["components"]["sdk"]["artifacts"][0].update(version="9.9.9"), "frozen input"),
    (lambda lock: lock["components"]["sdk"]["artifacts"][0].update(sourceRevision="d" * 40), "frozen input"),
    (lambda lock: lock.update(notes="TBD"), "placeholder"),
    # Release-level facts belong to the same atomic identity: a lock may neither invent one the
    # frozen inputs never declared nor drop one they did.
    (lambda lock: lock["contentDigests"].update(catalog="sha256:" + "e" * 64), "frozen input"),
    (lambda lock: lock["fixtures"].append(
        {"repository": "https://github.com/honua-io/extra-fixtures", "revision": "e" * 40}), "frozen input"),
    (lambda lock: lock.update(sbom=[{**lock["sbom"][0], "sha256": "sha256:" + "e" * 64}]), "frozen input"),
    (lambda lock: lock.update(provenance=lock["sbom"]), "frozen input"),
    (lambda lock: lock.update(
        notes="https://github.com/honua-io/honua-release@" + "e" * 40 + ":NOTES.md#sha256:" + "e" * 64),
     "frozen input"),
])
def test_rejects_wrong_candidate_and_incomplete_lock(candidate, mutation, reason):
    lock, paths, _ = candidate
    mutation(lock)
    with pytest.raises(ValueError, match=reason):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_manifest_bytes_cannot_move_after_freeze(candidate):
    lock, paths, _ = candidate
    paths[0].write_text(paths[0].read_text() + "# edited after freeze\n")
    with pytest.raises(ValueError, match="sourceInputs.platformManifest.sha256"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


@pytest.mark.parametrize("group", ["contractVersions", "schemaVersions"])
@pytest.mark.parametrize("mutation", ["add", "drop", "change"])
def test_version_maps_must_equal_frozen_declarations(candidate, group, mutation):
    lock, paths, _ = candidate
    versions = lock["components"]["sdk"][group]
    key = next(iter(versions))
    if mutation == "add":
        versions["undeclared"] = "9.9.9"
    elif mutation == "drop":
        versions.pop(key)
    else:
        versions[key] = "9.9.9"
    with pytest.raises(ValueError, match=group + ": lock differs from frozen input"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


@pytest.mark.parametrize("group", ["contractVersions", "schemaVersions"])
@pytest.mark.parametrize("value", [None, {}, [], {"api": "latest"}, {"api": ">=1"}, {"api": 1}, {"api": "TBD"}])
def test_incomplete_version_inputs_cannot_be_completed_only_in_lock(candidate, group, value):
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    if value is None:
        manifest["components"]["sdk"].pop(group)
    else:
        manifest["components"]["sdk"][group] = value
    paths[0].write_text(yaml.safe_dump(manifest))
    lock["sourceInputs"]["platformManifest"]["sha256"] = "sha256:" + hashlib.sha256(paths[0].read_bytes()).hexdigest()
    with pytest.raises(ValueError, match=group):
        bundle.bind(lock, *paths, "2026.1-rc.1")


@pytest.mark.parametrize("group", ["contractVersions", "schemaVersions"])
@pytest.mark.parametrize("version", sorted(FLOATING_TAGS | {"head"}) + ["EDGE", "Stable"])
def test_floating_version_declarations_cannot_be_bound(candidate, group, version):
    _assert_invalid_version_map_refused(candidate, group, {"metadata": version}, "floating")


@pytest.mark.parametrize("group", ["contractVersions", "schemaVersions"])
@pytest.mark.parametrize("name", ["database ", " database", "\tdatabase", "database\n", "\u00a0database"])
def test_padded_version_names_cannot_bypass_database_binding(candidate, group, name):
    _assert_invalid_version_map_refused(candidate, group, {name: "1"}, "version names")


def _assert_invalid_version_map_refused(candidate, group, versions, reason):
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    component = manifest["components"]["sdk"]
    assert "dbSchema" not in component
    assert "migrationJournalSha256" not in component
    component[group] = versions
    lock["components"]["sdk"][group] = versions
    paths[0].write_text(yaml.safe_dump(manifest))
    lock["sourceInputs"]["platformManifest"]["sha256"] = "sha256:" + hashlib.sha256(paths[0].read_bytes()).hexdigest()
    draft = bundle.generate(*paths)
    assert any(f".{group}:" in refusal and reason in refusal for refusal in draft.unresolved)
    assert draft.lock["components"]["sdk"][group] == {}
    with pytest.raises(ValueError, match=reason):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_real_package_schema_metadata_reaches_every_customer_record(candidate):
    import io
    import tarfile

    lock, paths, _ = candidate
    package = json.dumps({"name": "@honua/sdk", "version": "1.2.3",
                          "honua": {"contractVersions": {"admin": "v1"},
                                    "schemaVersions": {"metadata": "2.0.0-alpha.1"}}}).encode()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        member = tarfile.TarInfo("package/package.json")
        member.size = len(package)
        archive.addfile(member, io.BytesIO(package))
    published = paths[0].parent / "sdk-1.2.3.tgz"
    published.write_bytes(stream.getvalue())
    expected_hash = hashlib.sha512(published.read_bytes()).digest()
    integrity = "sha512-" + base64.b64encode(expected_hash).decode()
    with tarfile.open(published) as archive:
        metadata = json.load(archive.extractfile("package/package.json"))["honua"]
    manifest = yaml.safe_load(paths[0].read_text())
    manifest["components"]["sdk"].update(metadata)
    manifest["clientArtifacts"]["sdk"]["integrity"] = integrity
    paths[0].write_text(yaml.safe_dump(manifest))
    lock["sourceInputs"]["platformManifest"]["sha256"] = "sha256:" + hashlib.sha256(paths[0].read_bytes()).hexdigest()
    lock["components"]["sdk"]["artifacts"][0]["integrity"] = integrity
    bundle.bind(lock, *paths, "2026.1-rc.1")
    files = bundle.bundle_files(lock)
    bom = json.loads(files["bom.cdx.json"])
    sdk = next(entry for entry in bom["components"] if entry["name"] == "sdk")
    assert sdk["hashes"] == [{"alg": "SHA-512", "content": expected_hash.hex()}]
    properties = {prop["name"]: prop["value"] for prop in sdk["properties"]}
    assert properties["honua:contractVersions:admin"] == "v1"
    assert properties["honua:schemaVersions:metadata"] == "2.0.0-alpha.1"
    site = json.loads(files["platform-release.v1.json"])
    ledger = json.loads(files["compatibility-ledger.v1.json"])
    for document in (json.loads(files["platform-lock.json"]), site,
                     ledger["platformLocks"][site["lockDigest"]]["platformLock"]):
        assert document["components"]["sdk"]["contractVersions"] == {"admin": "v1"}
        assert document["components"]["sdk"]["schemaVersions"] == {"metadata": "2.0.0-alpha.1"}


@pytest.mark.parametrize("mutation,reason", [
    (lambda m: m["clientArtifacts"]["sdk"].pop("integrity"), "incomplete published identity"),
    (lambda m: m["clientArtifacts"]["sdk"].update(repository="honua-io/missing"), "exactly one component"),
    (lambda m: m["components"]["sdk"].update(artifactSourceRevision="f" * 40), "published identity conflicts"),
    (lambda m: m["clientArtifacts"].update(duplicate=copy.deepcopy(m["clientArtifacts"]["sdk"])), "duplicate published"),
])
def test_inventory_refusals_block_an_otherwise_complete_lock(candidate, mutation, reason):
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    mutation(manifest)
    paths[0].write_text(yaml.safe_dump(manifest))
    lock["sourceInputs"]["platformManifest"]["sha256"] = "sha256:" + hashlib.sha256(paths[0].read_bytes()).hexdigest()
    with pytest.raises(ValueError, match=reason):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_requested_patch_candidate_identity_is_preserved(candidate):
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    manifest["platformRelease"] = "2026.1.0-rc.1"
    paths[0].write_text(yaml.safe_dump(manifest))
    lock["platform"]["id"] = "honua-2026.1.0-rc.1"
    lock["sourceInputs"]["platformManifest"]["sha256"] = "sha256:" + hashlib.sha256(paths[0].read_bytes()).hexdigest()
    bundle.bind(lock, *paths, "2026.1.0-rc.1")
    assert bundle.build_bom(lock)["metadata"]["component"]["version"] == "honua-2026.1.0-rc.1"


def test_pending_published_client_is_never_omitted(candidate):
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    manifest["components"]["sdk"]["pendingPublishedClients"] = {"python": "publication-issue"}
    paths[0].write_text(yaml.safe_dump(manifest))
    lock["sourceInputs"]["platformManifest"]["sha256"] = "sha256:" + hashlib.sha256(paths[0].read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="published package coordinate is pending"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_secondary_mcp_package_must_match_published_version_and_hash(candidate):
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    published = {**manifest["clientArtifacts"]["sdk"], "package": "@honua/mcp-server", "version": "4.5.6"}
    manifest["clientArtifacts"]["honua-mcp-server"] = published
    paths[0].write_text(yaml.safe_dump(manifest))
    lock["sourceInputs"]["platformManifest"]["sha256"] = "sha256:" + hashlib.sha256(paths[0].read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="sdk: artifact denominator differs"):
        bundle.bind(lock, *paths, "2026.1-rc.1")
    artifact = {**lock["components"]["sdk"]["artifacts"][0], "coordinate": "@honua/mcp-server", "version": "4.5.6"}
    lock["components"]["sdk"]["artifacts"].append(artifact)
    bundle.bind(lock, *paths, "2026.1-rc.1")
    for field, value in (("version", "4.5.7"), ("integrity", "sha512-" + base64.b64encode(b"x" * 64).decode())):
        changed = copy.deepcopy(lock)
        changed["components"]["sdk"]["artifacts"][1][field] = value
        with pytest.raises(ValueError, match=r"components.sdk.artifacts\[1\].*frozen input"):
            bundle.bind(changed, *paths, "2026.1-rc.1")


def test_cli_rejects_tampering_and_refuses_to_replace_identity(candidate, tmp_path):
    lock, paths, _ = candidate
    source = tmp_path / "source.json"
    source.write_text(json.dumps(lock))
    output = tmp_path / "bundle"
    command = [sys.executable, str(ROOT / "tools/platform_lock_bundle.py"), str(source),
               "--manifest", str(paths[0]), "--matrix", str(paths[1]),
               "--label", "2026.1-rc.1", "--out-dir", str(output)]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert subprocess.run(command + ["--check"], capture_output=True).returncode == 0
    (output / "bom.cdx.json").write_text('{"components": []}')
    check = subprocess.run(command + ["--check"], capture_output=True, text=True)
    assert check.returncode == 1 and "bom.cdx.json: bytes differ" in check.stderr
    write = subprocess.run(command, capture_output=True, text=True)
    assert write.returncode == 1 and "refusing to overwrite" in write.stderr


def test_all_artifacts_and_image_architecture_metadata_appear(candidate):
    lock, _, _ = candidate
    image = {"kind": "image", "coordinate": "ghcr.io/honua-io/server", "version": "2.3.4",
             "sourceRevision": "e" * 40, "digest": "sha256:" + "f" * 64,
             "platformDigests": {"amd64": "sha256:" + "1" * 64, "arm64": "sha256:" + "2" * 64},
             "architectures": ["amd64", "arm64"]}
    lock["components"]["sdk"]["artifacts"].append(image)
    entries = [c for c in bundle.build_bom(lock)["components"] if c["name"] == "sdk"]
    assert len(entries) == 2
    assert entries[1]["version"] == "2.3.4"
    assert entries[1]["hashes"] == [{"alg": "SHA-256", "content": "f" * 64}]
    props = {p["name"]: p["value"] for p in entries[1]["properties"]}
    assert json.loads(props["honua:platformDigests"]) == image["platformDigests"]
    assert json.loads(props["honua:architectures"]) == ["amd64", "arm64"]


def test_workflows_require_signed_freeze_output_before_promotion():
    train = yaml.safe_load((ROOT / ".github/workflows/release-train.yml").read_text())
    freeze = train["jobs"]["freeze"]
    assert freeze["permissions"]["attestations"] == "write"
    steps = freeze["steps"]
    prepare = next(i for i, s in enumerate(steps) if "platform_lock_bundle.py" in s.get("run", ""))
    sign = next(i for i, s in enumerate(steps) if "actions/attest-build-provenance@" in s.get("uses", ""))
    assert prepare < sign
    assert steps[sign]["with"]["subject-path"] == "frozen-lock/platform-lock.json"
    report = "\n".join(s.get("run", "") for s in train["jobs"]["report"]["steps"])
    assert "cp candidate-input/frozen-lock/* out/certified-candidate/" in report
    assert "cp platform-lock.json" not in report
    promote = yaml.safe_load((ROOT / ".github/workflows/promote.yml").read_text())
    steps = promote["jobs"]["promote"]["steps"]
    verify = next(i for i, s in enumerate(steps) if "gh attestation verify candidate/platform-lock.json" in s.get("run", ""))
    finalize = next(i for i, s in enumerate(steps) if "finalize_release.py" in s.get("run", ""))
    assert verify < finalize
    command = steps[verify]["run"]
    for flag in ("--bundle", "--signer-workflow", "--source-digest", "--source-ref", "--check"):
        assert flag in command
    assert "generate_bom.py" not in steps[finalize]["run"]


def test_report_signature_boundary_allows_dry_run_but_refuses_unsigned_live(tmp_path):
    workflow = yaml.safe_load((ROOT / ".github/workflows/release-train.yml").read_text())
    command = next(s["run"] for s in workflow["jobs"]["report"]["steps"]
                   if "# Use only the attested freeze output" in s.get("run", ""))
    block = command.split("# Use only the attested freeze output", 1)[1]
    block = "# Use only the attested freeze output" + block.split("python tools/generate_evidence_index.py", 1)[0]
    output = tmp_path / "out/certified-candidate"
    output.mkdir(parents=True)
    def run(mode):
        return subprocess.run(["bash", "-euc", block], cwd=tmp_path, capture_output=True,
                              env={**os.environ, "CERTIFICATION_MODE": mode})
    assert run("dry-run").returncode == 0
    assert list(output.iterdir()) == []
    assert run("live").returncode == 1
    frozen = tmp_path / "candidate-input/frozen-lock"
    frozen.mkdir(parents=True)
    (frozen / "platform-lock.sigstore.json").write_bytes(b"signature transport fixture")
    (frozen / "platform-lock.json").write_bytes(b"canonical lock transport fixture")
    assert run("live").returncode == 0
    assert (output / "platform-lock.json").read_bytes() == b"canonical lock transport fixture"
    assert (output / "platform-lock.sigstore.json").read_bytes() == b"signature transport fixture"


def test_freeze_requires_committed_and_attested_lock_bytes_to_match(candidate, tmp_path):
    lock, _, _ = candidate
    workflow = yaml.safe_load((ROOT / ".github/workflows/release-train.yml").read_text())
    command = next(s["run"] for s in workflow["jobs"]["freeze"]["steps"]
                   if "platform_lock_bundle.py" in s.get("run", ""))
    condition = next(line.strip() for line in command.splitlines() if line.strip().startswith("cmp "))
    (tmp_path / "frozen-lock").mkdir()
    (tmp_path / "frozen-lock/platform-lock.json").write_bytes(bundle.canonical_bytes(lock))
    source = tmp_path / "platform-lock.json"
    source.write_text(json.dumps(lock, indent=2) + "\n")
    assert subprocess.run(["bash", "-c", condition], cwd=tmp_path, capture_output=True).returncode == 1
    source.write_bytes(bundle.canonical_bytes(lock))
    assert subprocess.run(["bash", "-c", condition], cwd=tmp_path, capture_output=True).returncode == 0


def test_bind_refuses_release_facts_no_frozen_input_declares(candidate):
    """An undeclared release-level fact cannot enter the signed candidate identity."""
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    manifest["platformLockEvidence"].pop("notes")
    paths[0].write_text(yaml.safe_dump(manifest))
    lock["sourceInputs"]["platformManifest"]["sha256"] = (
        "sha256:" + hashlib.sha256(paths[0].read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="notes: frozen inputs declare no notes"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def _refreeze(lock, paths, manifest):
    paths[0].write_text(yaml.safe_dump(manifest))
    lock["sourceInputs"]["platformManifest"]["sha256"] = (
        "sha256:" + hashlib.sha256(paths[0].read_bytes()).hexdigest())


def test_bind_refuses_evidence_that_is_not_bound_to_the_candidate(candidate):
    """The freeze job attests straight after bind(): unbound evidence must never be signed."""
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    dropped = manifest["platformLockEvidence"]["sbom"].pop()["component"]
    lock["sbom"] = [row for row in lock["sbom"] if row["component"] != dropped]
    _refreeze(lock, paths, manifest)
    with pytest.raises(ValueError, match=f"no SBOM reference covers the candidate artifacts of {dropped}"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_bind_refuses_evidence_naming_a_component_outside_the_candidate(candidate):
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    manifest["platformLockEvidence"]["provenance"][0]["component"] = "not-a-component"
    lock["provenance"][0] = dict(lock["provenance"][0], component="not-a-component")
    _refreeze(lock, paths, manifest)
    with pytest.raises(ValueError, match="not a component of this candidate"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_bind_refuses_an_unstamped_artifact_version_a_lock_tries_to_supply(candidate):
    """Generator version refusals are fatal: a hand lock cannot invent the released version."""
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    manifest["components"]["sdk"]["version"] = "pre-release"
    manifest["components"]["sdk"].pop("artifactVersion", None)
    _refreeze(lock, paths, manifest)
    with pytest.raises(ValueError, match=r"artifacts\[0\]\.version: source snapshot/pre-release"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_bind_refuses_a_version_the_frozen_inputs_do_not_release(candidate, monkeypatch):
    lock, paths, _ = candidate
    draft = bundle.generate(*paths)
    draft.unresolved.clear()
    draft.lock["components"]["sdk"]["artifacts"][0].pop("version")
    monkeypatch.setattr(bundle, "generate", lambda *args, **kwargs: draft)
    with pytest.raises(ValueError, match=r"sdk\.artifacts\[0\]\.version: lock adds a version"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


@pytest.mark.parametrize("field", ["artifactVersion", "version"])
def test_bind_refuses_an_rc_suffixed_imaged_version_in_a_ga_lock(candidate, field):
    """A GA freeze names 2026.1.0; an RC stamp on artifactVersion or a plain version is fatal (R22)."""
    lock, paths, _ = candidate
    lock["platform"]["id"] = "honua-2026.1"
    manifest = yaml.safe_load(paths[0].read_text())
    manifest["platformRelease"] = "2026.1"
    manifest["components"]["honua-helm"] = {
        "repository": "https://github.com/honua-io/honua-helm", "sha": REVISION, "lifecycleStatus": "Preview",
        "artifact": "oci-chart:honua", "digest": "sha256:" + "d" * 64, "artifactSourceRevision": REVISION,
        "architectures": ["amd64", "arm64"], "artifactSha256": "sha256:" + "e" * 64,
        "contractVersions": {"chart": "v1"}, "schemaVersions": {"values": "1.0.0"},
        "version": "pre-release", "artifactVersion": "2026.1.0"}
    manifest["components"]["honua-helm"][field] = "2026.1.0-rc.3"
    _refreeze(lock, paths, manifest)
    with pytest.raises(ValueError, match=rf"honua-helm\.{field} '2026\.1\.0-rc\.3' must (be pre-release or|be) "
                                         r"the platform version '2026\.1\.0' of platformRelease '2026\.1'"):
        bundle.bind(lock, *paths, "2026.1")


def test_bind_refuses_sbom_the_frozen_inputs_never_declared(candidate):
    """A lock cannot supply its own SBOM: the frozen inputs are the only declaration."""
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    manifest["platformLockEvidence"]["sbom"] = []
    _refreeze(lock, paths, manifest)
    with pytest.raises(ValueError, match="immutable SBOM references and hashes are not declared"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def _image_candidate(candidate, image, platform_digests):
    """Re-freeze the candidate with one component published as a registry image."""
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    declared = manifest["components"]["sdk"]
    for key in ("artifact", "version"):
        declared.pop(key)
    declared.update({"image": f"{image['coordinate']}:candidate", "digest": image["digest"],
                     "artifactVersion": "1.2.3", "architectures": image["architectures"],
                     "platformDigests": platform_digests})
    manifest["clientArtifacts"].pop("sdk")
    lock["components"]["sdk"]["artifacts"] = [{
        "kind": "image", "coordinate": image["coordinate"], "version": "1.2.3",
        "sourceRevision": "c" * 40, "digest": image["digest"],
        "architectures": image["architectures"], "platformDigests": platform_digests}]
    _refreeze(lock, paths, manifest)
    return lock, paths


def test_bind_verifies_image_architectures_against_the_registry(candidate, registry_docker):
    image = registry_docker["honua-console"]
    lock, paths = _image_candidate(candidate, image, image["platformDigests"])
    bundle.bind(lock, *paths, "2026.1-rc.1")


@pytest.mark.parametrize("tamper", ["swapped", "foreign"])
def test_bind_refuses_image_architectures_the_registry_disagrees_with(candidate, registry_docker, tamper):
    """Manifest and lock agree with each other and are well-formed; only the registry index
    proves them wrong, so bind must consult it before the freeze job signs the lock."""
    image = registry_docker["honua-console"]
    amd64, arm64 = image["platformDigests"]["amd64"], image["platformDigests"]["arm64"]
    declared = ({"amd64": arm64, "arm64": amd64} if tamper == "swapped"
                else {"amd64": amd64, "arm64": registry_docker["honua-server"]["platformDigests"]["arm64"]})
    lock, paths = _image_candidate(candidate, image, declared)
    with pytest.raises(ValueError, match="platformDigests do not match registry Linux architecture identities"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_pending_qualification_is_checked_exactly_and_never_signable(candidate):
    lock, paths, _ = candidate
    data = yaml.safe_load(paths[0].read_text())
    for field in ('sbom', 'provenance', 'notes', 'fixtures'):
        del data['platformLockEvidence'][field]
    # This candidate has no deployment-owned denominator; declare the tested one explicitly.
    data['disasterRecovery'] = {'substrates': {'postgresql': True}}
    paths[0].write_text(yaml.safe_dump(data))
    draft = bundle.generate(*paths, qualification=True)
    assert draft.unresolved == []
    bundle.bind_qualification(draft.lock, *paths, '2026.1-rc.1', image_inspector=None)
    with pytest.raises(ValueError):
        bundle.bind(draft.lock, *paths, '2026.1-rc.1', image_inspector=None)
    forged = copy.deepcopy(draft.lock)
    forged['notes'] = lock['notes']
    with pytest.raises(ValueError, match='qualification lock differs'):
        bundle.bind_qualification(forged, *paths, '2026.1-rc.1', image_inspector=None)


def test_qualification_binding_rejects_boolean_integer_and_input_hash_drift(candidate):
    _, paths, _ = candidate
    data = yaml.safe_load(paths[0].read_text())
    data['disasterRecovery'] = {'substrates': {'postgresql': True}}
    paths[0].write_text(yaml.safe_dump(data))
    draft = bundle.generate(*paths, qualification=True)
    for mutate in (lambda lock: lock['disasterRecovery']['substrates'].update(postgresql=1),
                   lambda lock: lock['sourceInputs']['platformManifest'].update(sha256='sha256:' + '0' * 64)):
        forged = copy.deepcopy(draft.lock)
        mutate(forged)
        with pytest.raises(ValueError, match='qualification lock differs'):
            bundle.bind_qualification(forged, *paths, '2026.1-rc.1', image_inspector=None)


def test_unsigned_qualification_cli_derives_bom_and_preserves_complete_signing_refusal(candidate, tmp_path):
    _, paths, _ = candidate
    data = yaml.safe_load(paths[0].read_text())
    data['disasterRecovery'] = {'substrates': {'postgresql': True}}
    for field in ('sbom', 'provenance', 'notes', 'fixtures'):
        del data['platformLockEvidence'][field]
    paths[0].write_text(yaml.safe_dump(data))
    lock = bundle.generate(*paths, qualification=True).lock
    source = tmp_path / 'qualification-lock.json'
    source.write_bytes(bundle.canonical_bytes(lock))
    output = tmp_path / 'qualification'
    command = [sys.executable, str(ROOT / 'tools/platform_lock_bundle.py'), str(source),
               '--manifest', str(paths[0]), '--matrix', str(paths[1]), '--label', '2026.1-rc.1',
               '--out-dir', str(output)]
    assert subprocess.run(command + ['--qualification'], capture_output=True).returncode == 0
    assert (output / 'platform-lock.json').read_bytes() == source.read_bytes()
    assert (output / 'bom.cdx.json').read_bytes() == bundle.canonical_bytes(bundle.build_bom(lock))
    assert not list(output.glob('*sigstore*'))
    assert subprocess.run(command + ['--qualification', '--check'], capture_output=True).returncode == 0
    assert subprocess.run(command, capture_output=True).returncode != 0
    malformed = copy.deepcopy(lock)
    malformed['components']['sdk']['artifacts'][0]['version'] = '9.9.9'
    source.write_bytes(bundle.canonical_bytes(malformed))
    assert subprocess.run(command + ['--qualification'], capture_output=True).returncode != 0


def test_nightly_bom_and_rollback_verify_the_exact_qualification_draft():
    train = yaml.safe_load((ROOT / '.github/workflows/release-train.yml').read_text())['jobs']
    assert train['gate_sbom']['with']['candidate_snapshot'] == '${{ inputs.nightly }}'
    assert train['gate_one_operation_rollback']['with']['candidate_snapshot'] == '${{ inputs.nightly }}'
    sbom = yaml.safe_load((ROOT / '.github/workflows/gate-sbom.yml').read_text())
    assert 'candidate_snapshot' not in sbom[True]['workflow_dispatch']['inputs']
    steps = sbom['jobs']['platform-sbom']['steps']
    download = next(s for s in steps if s.get('name') == 'Use the exact unsigned nightly qualification lock')
    assert download['if'] == 'inputs.candidate_snapshot'
    assert download['with']['name'] == 'candidate-manifest'
    generation = next(s for s in steps if s.get('name') == 'Generate aggregated platform BOM')
    assert 'ARGS+=(--qualification)' in generation['run']
    assert '--out-dir bom/locked "${ARGS[@]}"' in generation['run']
    rollback = yaml.safe_load((ROOT / '.github/workflows/rollback-certification.yml').read_text())
    verification = next(s for s in rollback['jobs']['certify']['steps']
                        if s.get('name') == 'Resolve and verify retained lock A and frozen lock B')
    assert '--qualification --check' in verification['run']
    assert 'gh attestation verify _candidate/platform-manifest.yaml' in verification['run']
    assert 'gh attestation verify _candidate/compatibility-matrix.yaml' in verification['run']


def test_bind_keeps_a_ruled_preview_chart_out_of_the_lock_and_its_ledger(candidate, tmp_path, monkeypatch):
    from test_platform_lock import _helm_inputs, HELM_RULING
    import generate_platform_lock
    _, paths, _ = candidate
    helm_dir = tmp_path / "helm"
    helm_dir.mkdir()
    helm_manifest, helm_matrix, overrides = _helm_inputs(helm_dir)
    manifest = yaml.safe_load(paths[0].read_text())
    manifest["disasterRecovery"] = {
        "topology": "local-docker-single-tenant",
        "objectives": {"rpoMs": 300000, "rtoMs": 900000},
        "substrates": {"postgresql": True, "object-storage": True,
                       "job-queue": True, "transactional-outbox": True, "workflow-cursors": True},
    }
    manifest["components"]["honua-helm"] = yaml.safe_load(helm_manifest.read_text())["components"]["honua-helm"]
    paths[0].write_text(yaml.safe_dump(manifest))
    paths[1].write_text(helm_matrix.read_text())
    monkeypatch.setattr(generate_platform_lock, "decision_overrides_path", lambda release: overrides)
    draft = generate_platform_lock.generate(*paths)
    assert draft.unresolved == []
    helm = draft.lock["components"]["honua-helm"]
    assert helm["artifactIdentityModel"] == "preview-out-of-lock"
    bundle.bind(copy.deepcopy(draft.lock), *paths, "2026.1-rc.1")
    ledger = bundle.build_ledger(draft.lock)
    assert {"component": "honua-helm", "reason": f"Preview, out of the lock under ruling {HELM_RULING}"} in [
        {key: item[key] for key in ("component", "reason")} for item in ledger["experimentalExclusions"]]
    assert all(edge["component"] != "honua-helm" for edge in
               next(iter(ledger["platformLocks"].values()))["releaseArtifacts"])
    assert all(entry["name"] != "honua-helm" for entry in bundle.build_bom(draft.lock)["components"])
    tampered_model = copy.deepcopy(draft.lock)
    tampered_model["components"]["honua-helm"]["artifactIdentityModel"] = "published"
    tampered_model["components"]["honua-helm"].pop("outOfLock")
    with pytest.raises(ValueError, match="must contain at least one released artifact"):
        bundle.bind(tampered_model, *paths, "2026.1-rc.1")
    tampered_ruling = copy.deepcopy(draft.lock)
    tampered_ruling["components"]["honua-helm"]["outOfLock"] = {"ruling": "different-ruling"}
    with pytest.raises(ValueError, match="components.honua-helm.outOfLock.ruling"):
        bundle.bind(tampered_ruling, *paths, "2026.1-rc.1")


def test_bind_refuses_a_lock_whose_installer_package_differs_from_the_frozen_input(candidate):
    lock, paths, _ = candidate
    bundle.bind(copy.deepcopy(lock), *paths, "2026.1-rc.1")
    lock["installer"]["package"]["templateSha256"] = "sha256:" + "9" * 64
    with pytest.raises(ValueError, match="installer: lock differs from frozen input"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_bind_refuses_a_lock_without_the_manifest_installer(candidate):
    lock, paths, _ = candidate
    manifest = yaml.safe_load(paths[0].read_text())
    del manifest["installer"]
    _refreeze(lock, paths, manifest)
    with pytest.raises(ValueError, match=r"\$\.installer: the installer commit and candidate package are not declared"):
        bundle.bind(lock, *paths, "2026.1-rc.1")


def test_bom_readme_documents_lock_derived_released_bom():
    readme = (ROOT / "bom/README.md").read_text(encoding="utf-8")
    released, _, gate_section = readme.partition("**Wired (gate f):**")
    assert gate_section, "bom/README.md must keep the gate-sbom section"
    for required in ("tools/platform_lock_bundle.py", "build_bom", "platform-lock.json",
                     "tools/test_platform_lock_bundle.py", "honua:platformLockDigest",
                     "honua:coordinate", "honua:artifactSourceRevision", "promote.yml"):
        assert required in released
    assert "generate_bom.py" not in released
    assert "manifest-derived aggregate" not in readme
    assert "generate_bom.py" in gate_section and "bootstrap mode" in gate_section
