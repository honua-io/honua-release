"""Generation boundaries for client source declarations."""
import base64
import hashlib
import io
import json
import runpy
import zipfile
from pathlib import Path

import pytest

import dotnet_ledger as ledger
import sdk_matrix


ROOT = Path(__file__).resolve().parents[1]
SHA = "b" * 40
SOURCE = json.dumps(dict(schemaVersion="1.0.0", sourceRepository=ledger.REPOSITORY, operations=[{}])).encode()


def bundle(revision=SHA, body=SOURCE):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("source-revision.txt", revision + "\n")
        if body is not None:
            archive.writestr(ledger.LEDGER, body)
    data = stream.getvalue()
    return data, "sha256:" + hashlib.sha256(data).hexdigest()


def test_tracked_ledger_uses_checked_source_blob(monkeypatch):
    assert ledger.REPOSITORY == "honua-io/honua-sdk-dotnet"
    sha = hashlib.sha1(f"blob {len(SOURCE)}\0".encode() + SOURCE).hexdigest()
    replies = {
        f"git/trees/{SHA}?recursive=1": {
            "tree": [{"path": "contracts/sdk-certification.v1.json", "sha": sha}], "truncated": False,
        },
        f"git/blobs/{sha}": {"content": base64.b64encode(SOURCE).decode()},
    }
    monkeypatch.setattr(ledger, "api", lambda path: json.dumps(replies[path]).encode())
    assert ledger.fetch(SHA) == SOURCE
    replies[f"git/blobs/{sha}"]["content"] = "e30="
    with pytest.raises(ValueError, match="blob"):
        ledger.fetch(SHA)


@pytest.mark.parametrize("problem", ["none", "digest", "revision", "expired", "duplicate", "run", "event",
                                      "fork", "truncated", "absent", "empty"])
def test_generated_ledger_is_bound_to_trunk_push(monkeypatch, problem):
    data, digest = bundle("a" * 40 if problem == "revision" else SHA,
                          None if problem == "absent" else b"{}" if problem == "empty" else SOURCE)
    run = dict(id=45, head_sha="c" * 40 if problem == "run" else SHA, head_branch="trunk",
               event="pull_request" if problem == "event" else "push", conclusion="success",
               head_repository=dict(full_name="other/repo" if problem == "fork" else ledger.REPOSITORY))
    artifact = dict(id=12, name=ledger.ARTIFACT, expired=problem == "expired",
                    digest="sha256:wrong" if problem == "digest" else digest)
    replies = {
        f"git/trees/{SHA}?recursive=1": dict(tree=[], truncated=problem == "truncated"),
        f"actions/workflows/ci.yml/runs?branch=trunk&event=push&status=success&head_sha={SHA}": dict(workflow_runs=[run]),
        f"actions/runs/45/artifacts?name={ledger.ARTIFACT}": dict(artifacts=[artifact] * (2 if problem == "duplicate" else 1)),
        "actions/artifacts/12/zip": data,
    }

    def api(path):
        value = replies[path]
        return value if isinstance(value, bytes) else json.dumps(value).encode()

    monkeypatch.setattr(ledger, "api", api)
    if problem == "none":
        assert ledger.fetch(SHA) == SOURCE
    elif problem in {"digest", "revision"}:
        with pytest.raises(ValueError, match=f"{problem} mismatch"):
            ledger.fetch(SHA)
    else:
        with pytest.raises(ValueError):
            ledger.fetch(SHA)


def test_js_identity_binds_coverage_and_contract(tmp_path):
    identity = runpy.run_path(str(ROOT / "certification/generate-protocol-requirements.py"))["sdk_js_identity"]
    assert identity()[0] == "@honua/sdk-js"
    identity.__globals__["SOURCES"] = tmp_path
    directory = tmp_path / "sdk-js"
    directory.mkdir()
    version = "1.0.0-alpha.0"
    coverage = dict(sdk=dict(package="@honua/sdk", version=version), ui=dict(package="@honua/ui", version=version))
    protocol = dict(canonicalClient="@honua/sdk", clientVersion=version, sourceRepository="honua-io/honua-sdk-js")

    def check():
        (directory / "sdk-coverage.v1.json").write_text(json.dumps(coverage))
        (directory / "protocol-certification.v1.json").write_text(json.dumps(protocol))
        return identity()

    assert check() == ("@honua/sdk", version)
    for row, field, bad in ((coverage["sdk"], "package", "@honua/sdk-js"), (coverage["ui"], "version", "1.0.1"),
                            (protocol, "clientVersion", "0.5.2"), (protocol, "sourceRepository", "other/repo"),
                            (coverage["sdk"], "version", "^1.0.0")):
        before = row[field]
        row[field] = bad
        with pytest.raises(ValueError):
            check()
        row[field] = before


def sdk_version_checks(tmp_path, package, version):
    generator = runpy.run_path(str(ROOT / "certification/generate-protocol-requirements.py"))
    assert generator["is_exact_semver"] is sdk_matrix.is_exact_semver
    generator["sdk_js_identity"].__globals__["SOURCES"] = tmp_path
    declarations = {
        "sdk-js/sdk-coverage.v1.json": dict(sdk=dict(package=package, version=version),
                                           ui=dict(package="@honua/ui", version=version)),
        "sdk-js/protocol-certification.v1.json": dict(canonicalClient=package, clientVersion=version,
                                                     sourceRepository="honua-io/honua-sdk-js"),
        "sdk-python/protocol-certification.v1.json": dict(canonicalClient="Honua SDK Python", clientVersion=version,
                                                         sourceRepository="honua-io/honua-sdk-python"),
        "sdk-dotnet/release-please-manifest.json": {".": version},
    }
    for name, declaration in declarations.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(json.dumps(declaration))
    manifest = {
        "components": {"sdk-js": dict(artifact=f"npm:{package}", version=version, sha=SHA)},
        "clientArtifacts": {"sdk-js": dict(package=package, version=version, sourceSha=SHA)},
    }
    return [
        (sdk_matrix._pinned_js_package, (manifest, "sdk-js"), package),
        (generator["sdk_js_identity"], (), (package, version)),
        (generator["source_sdk_version"], ("sdk-python",), version),
        (generator["source_sdk_version"], ("sdk-dotnet",), version),
    ]


@pytest.mark.parametrize("package", ["@honua/sdk-js", "@honua/sdk"])
def test_matrix_and_generator_accept_prerelease_with_build_metadata(tmp_path, package):
    for check, args, expected in sdk_version_checks(tmp_path, package, "1.2.3-rc.0+build.001"):
        assert check(*args) == expected


@pytest.mark.parametrize("package", ["@honua/sdk-js", "@honua/sdk"])
@pytest.mark.parametrize("version", ["1.2.3-01", "1.2.3+", "v1.2.3", "1.2.3\n", 123, None])
def test_matrix_and_generator_reject_inexact_versions(tmp_path, package, version):
    for check, args, _ in sdk_version_checks(tmp_path, package, version):
        with pytest.raises(ValueError, match="exact"):
            check(*args)
