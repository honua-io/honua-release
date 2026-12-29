"""gate-sbom names every .NET package the server image ships, or refuses the bill of materials."""
import json
from pathlib import Path

import pytest
import yaml

import image_dependency_bom as bom

DIGEST = "sha256:" + "a" * 64
SHA = "b" * 40
LOCK = {"version": 2, "dependencies": {
    "net11.0": {"Npgsql": {"type": "Direct", "resolved": "10.0.1"},
                "SkiaSharp": {"type": "Transitive", "resolved": "3.119.2"},
                "honua.core": {"type": "Project"}},
    "net11.0/linux-x64": {"runtime.linux-x64.Microsoft.DotNet.ILCompiler": {"type": "Transitive", "resolved": "11.0.0"}}}}
OPERATING_SYSTEM = [{"type": "library", "name": "openssl", "purl": "pkg:deb/ubuntu/openssl@3.5?arch=amd64"}]


def package(name, version, **extra):
    return {"type": "library", "name": name, "version": version, "purl": f"pkg:nuget/{name}@{version}", **extra}


SHIPPED = [package("Npgsql", "10.0.1"), package("SkiaSharp", "3.119.2"),
           package("runtime.linux-x64.Microsoft.DotNet.ILCompiler", "11.0.0", scope="excluded")]


def verified(components, digest=DIGEST, predicate_type=bom.CYCLONEDX_PREDICATE):
    return [{"verificationResult": {"statement": {
        "subject": [{"digest": {"sha256": digest.removeprefix("sha256:")}}],
        "predicateType": predicate_type, "predicate": {"components": components}}}}]


@pytest.fixture
def gate(monkeypatch, tmp_path, capsys):
    """Run the command on a scanned image; `gh` answers with the given lock file and attestations."""
    manifest = {"components": {"honua-server": {
        "image": "ghcr.io/honua-io/honua-server:nightly", "sha": SHA,
        "platformDigests": {"amd64": DIGEST, "arm64": "sha256:" + "c" * 64},
        "imageLabels": {"whenDeclared": {"honua.store.profile": "postgis"}}}}}
    (tmp_path / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    scan = tmp_path / "scan.cdx.json"

    def run(attestations=None, lock=LOCK, scanned_digest=DIGEST, architecture="amd64"):
        calls = []

        def gh(*arguments):
            calls.append(arguments)
            return lock if arguments[0] == "api" else attestations

        monkeypatch.setattr(bom, "_gh_json", gh)
        scan.write_text(json.dumps({"metadata": {"component": {"version": scanned_digest}},
                                    "components": OPERATING_SYSTEM}))
        code = bom.main(["--manifest", str(tmp_path / "manifest.yaml"), "--architecture", architecture,
                         "--scan", str(scan)])
        return code, capsys.readouterr().out.strip(), json.loads(scan.read_text()), calls

    return run


def test_operating_system_packages_alone_are_refused_and_the_missing_packages_named(gate):
    code, why, _, _ = gate(attestations=None)
    assert code == 1
    assert why == ("3 of 3 locked .NET packages are missing: Npgsql 10.0.1, SkiaSharp 3.119.2, "
                   "runtime.linux-x64.Microsoft.DotNet.ILCompiler 11.0.0")


def test_the_attested_packages_complete_the_scan_and_keep_the_image_digest(gate):
    code, why, merged, calls = gate(attestations=verified(SHIPPED))
    assert (code, why) == (0, "4 components, all 3 locked .NET packages included")
    assert merged["components"] == OPERATING_SYSTEM + SHIPPED
    assert merged["metadata"]["component"]["version"] == DIGEST
    lock_call, attestation_call = calls
    assert lock_call[-1].endswith(f"/eng/nuget-locks/honua-server.aot-postgis.linux-x64.lock.json?ref={SHA}")
    assert f"oci://ghcr.io/honua-io/honua-server@{DIGEST}" in attestation_call
    assert attestation_call[attestation_call.index("--source-digest") + 1] == SHA


@pytest.mark.parametrize("attestations,missing", [
    (verified(SHIPPED[1:]), "1 of 3 locked .NET packages are missing: Npgsql 10.0.1"),
    (verified([package("Npgsql", "9.0.0"), *SHIPPED[1:]]), "1 of 3 locked .NET packages are missing: Npgsql 10.0.1"),
    (verified(SHIPPED, digest="sha256:" + "d" * 64), "3 of 3"),
    (verified(SHIPPED, predicate_type="https://slsa.dev/provenance/v1"), "3 of 3"),
], ids=["absent package", "other version", "other image", "not a bill of materials"])
def test_an_incomplete_or_foreign_statement_is_refused(gate, attestations, missing):
    code, why, _, _ = gate(attestations=attestations)
    assert code == 1 and why.startswith(missing)


@pytest.mark.parametrize("arguments,reason", [
    ({"lock": None}, "cannot read eng/nuget-locks/"),
    ({"lock": {"dependencies": {}}}, "resolves no package"),
    ({"lock": {"message": "moved"}}, "could not be checked"),
    ({"scanned_digest": "sha256:" + "e" * 64}, "describes sha256:e"),
])
def test_an_unreadable_source_is_refused(gate, arguments, reason):
    code, why, _, _ = gate(attestations=verified(SHIPPED), **arguments)
    assert code == 1 and reason in why


@pytest.mark.parametrize("architecture,runtime,digest", [
    ("amd64", "linux-x64", DIGEST), ("arm64", "linux-arm64", "sha256:" + "c" * 64)])
def test_the_lock_and_the_attestation_are_those_of_the_pinned_build(gate, architecture, runtime, digest):
    _, _, _, (lock_read, attestation_read) = gate(
        attestations=verified(SHIPPED, digest), scanned_digest=digest, architecture=architecture)
    assert lock_read[-1] == (f"repos/honua-io/honua-server/contents/eng/nuget-locks/"
                             f"honua-server.aot-postgis.{runtime}.lock.json?ref={SHA}")
    assert attestation_read == (
        "attestation", "verify", f"oci://ghcr.io/honua-io/honua-server@{digest}", "--repo", "honua-io/honua-server",
        "--signer-workflow", "honua-io/honua-server/.github/workflows/nightly-container-build.yml", "--source-digest", SHA,
        "--predicate-type", "https://cyclonedx.org/bom", "--format", "json")


def test_names_compare_as_nuget_does():
    encoded = {"purl": "pkg:nuget/npgsql@10.0.1%2Bbuild.5"}
    assert bom.nuget_components([encoded]).keys() == {("npgsql", "10.0.1")}
