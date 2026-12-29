"""The customer-install-manifest.json publication gate must be able to fail on every rule it claims."""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_customer_install_manifest as vcim  # noqa: E402

DRIFTED_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "customer-install-manifest-drifted-pin.json"


@pytest.fixture(scope="module")
def committed():
    # Mutation controls use the customer's original client binding, so advancing
    # today's platform pins cannot add unrelated errors to a one-field control.
    # Separate CLI tests below exercise the real moving platform manifest.
    platform = vcim._load_yaml(vcim.PLATFORM_MANIFEST_PATH)
    platform["clientArtifacts"] = vcim.load_rehearsal_binding()["clientArtifacts"]
    return (
        vcim.load_customer_manifest(vcim.CUSTOMER_MANIFEST_PATH),
        json.loads(vcim.SCHEMA_PATH.read_text(encoding="utf-8")),
        platform,
        vcim._load_yaml(vcim.LEDGER_PATH),
    )


def _errors(committed, mutate=None, *, platform_mutate=None, ledger=None):
    document, schema, platform, committed_ledger = (copy.deepcopy(part) for part in committed)
    if mutate:
        mutate(document)
    if platform_mutate:
        platform_mutate(platform)
    return vcim.validate(document, schema, platform, committed_ledger if ledger is None else ledger)


def _candidate(committed):
    server = committed[2]["components"]["honua-server"]
    return server["digest"], server["sha"]


# An explicit rehearsal server distinct from the certified candidate (the 2026-09-08 rehearsal pin),
# so the drift rules are exercised whether or not the committed profile matches the candidate.
REHEARSAL_DIGEST = "sha256:273b4c616e806b8ac2809946659986960a1803e55bda79d99db5f3955b6c30b9"
REHEARSAL_SHA = "5a657b9eaed7cdeac915d584ad58c028a52ca61e"


def _rehearsal(d):
    d["server"].update(image=f"ghcr.io/honua-io/honua-server@{REHEARSAL_DIGEST}", sourceSha=REHEARSAL_SHA,
                       manifestUrl=f"https://ghcr.io/v2/honua-io/honua-server/manifests/{REHEARSAL_DIGEST}")


def test_committed_customer_manifest_passes(committed):
    assert _errors(committed) == []


def test_drifted_pin_fixture_fails_with_one_precise_message(committed):
    document = vcim.load_customer_manifest(DRIFTED_FIXTURE)
    _, schema, platform, ledger = committed
    errors = vcim.validate(document, schema, platform, ledger)
    assert errors == [
        "$.clients.honua-sdk.digest: 'sha256:" + "0" * 64 + "' drifted from platform-manifest.yaml "
        "clientArtifacts.honua-sdk-python-wheel.digest "
        f"{platform['clientArtifacts']['honua-sdk-python-wheel']['digest']!r}"
    ]


def test_cli_exits_nonzero_on_the_drifted_fixture(capsys):
    assert vcim.main([str(DRIFTED_FIXTURE)]) == 1
    assert "$.clients.honua-sdk.digest" in capsys.readouterr().err
    assert vcim.main([]) == 0


def test_fixture_differs_from_the_committed_manifest_only_in_the_drifted_pin(committed):
    document, _, platform, _ = committed
    fixture = vcim.load_customer_manifest(DRIFTED_FIXTURE)
    live = document["clients"]["honua-sdk"]["digest"]
    platform_pin = platform["clientArtifacts"]["honua-sdk-python-wheel"]["digest"]
    assert fixture["clients"]["honua-sdk"]["digest"] not in {live, platform_pin}
    assert fixture["alternativeClients"]["honua-sdk-dotnet"] == document["alternativeClients"]["honua-sdk-dotnet"]
    fixture["clients"]["honua-sdk"]["digest"] = live
    assert fixture == document


@pytest.mark.parametrize(("mutate", "expected"), [
    (lambda d: d.pop("cleanWindowsQualification"), "'cleanWindowsQualification' is a required property"),
    (lambda d: d.update(exactCandidateQualification="false"), "$.exactCandidateQualification: 'false' is not of type 'boolean'"),
    (lambda d: d.update(schemaVersion=2), "$.schemaVersion: 1 was expected"),
    (lambda d: d.update(status="certified"), "$.status: 'certified' is not one of"),
    (lambda d: d.update(sourceManifest="other.yaml"), "$.sourceManifest: 'platform-manifest.yaml' was expected"),
    (lambda d: d.update(verifiedAt="2026-02-30"), "$.verifiedAt: '2026-02-30' is not a calendar date"),
    (lambda d: d["server"].update(image="ghcr.io/honua-io/honua-server:nightly"), "$.server.image: 'ghcr.io/honua-io/honua-server:nightly' does not match"),
    (lambda d: d["server"].update(sourceSha="5a657b9"), "$.server.sourceSha: '5a657b9' does not match"),
    (lambda d: d["clients"]["honua-sdk"].update(digest="sha256:abc"), "$.clients.honua-sdk.digest: 'sha256:abc' does not match"),
    (lambda d: d["clients"]["honua-sdk"].pop("filename"), "'filename' is a required property"),
    (lambda d: d["clients"]["mcp"].update(extra=True), "Additional properties are not allowed ('extra' was unexpected)"),
    (lambda d: d["supportingImages"].update(redis="redis:7.4-alpine"), "$.supportingImages.redis: 'redis:7.4-alpine' does not match"),
    (lambda d: d["alternativeClients"]["honua-sdk-js"].pop("integrity"), "'integrity' is a required property"),
])
def test_malformed_entries_fail_the_schema(committed, mutate, expected):
    assert any(expected in error for error in _errors(committed, mutate))


def test_pre_cut_rehearsal_cannot_claim_qualification(committed):
    errors = _errors(committed, lambda d: d.update(exactCandidateQualification=True))
    assert "$.status: a pre-cut-rehearsal profile cannot claim exact-candidate or clean-Windows qualification" in errors


def test_clean_windows_qualification_requires_exact_candidate(committed):
    errors = _errors(committed, lambda d: d.update(cleanWindowsQualification=True))
    assert any(error.startswith("$.cleanWindowsQualification: true requires exactCandidateQualification true") for error in errors)


def test_release_candidate_must_be_the_exact_certified_candidate(committed):
    def rehearsal_as_release_candidate(d):
        _rehearsal(d)
        d.update(status="release-candidate", exactCandidateQualification=True)

    errors = _errors(committed, rehearsal_as_release_candidate)
    assert any(error.startswith("$.exactCandidateQualification: true but the server is not the certified candidate") for error in errors)


def test_release_candidate_matching_the_candidate_must_be_in_the_ledger(committed):
    digest, sha = _candidate(committed)

    def to_candidate(d):
        d.update(status="release-candidate", exactCandidateQualification=True)
        d["server"].update(image=f"ghcr.io/honua-io/honua-server@{digest}", sourceSha=sha,
                           manifestUrl=f"https://ghcr.io/v2/honua-io/honua-server/manifests/{digest}")

    errors = _errors(committed, to_candidate)
    assert errors == [f"$.server.image: release-candidate digest {digest} is not recorded in any compatibility-ledger platform lock"]
    ledger = {"platformLocks": {"sha256:" + "a" * 64: {"platformLock": {"components": {"honua-server": {
        "source": {"revision": sha}, "artifacts": [{"kind": "image", "digest": digest}]}}}}}}
    assert _errors(committed, to_candidate, ledger=ledger) == []


def test_rehearsal_server_may_differ_from_the_candidate_but_never_half_match(committed):
    digest, sha = _candidate(committed)

    assert _errors(committed, _rehearsal) == []

    def same_sha_other_digest(d):
        _rehearsal(d)
        d["server"]["sourceSha"] = sha

    errors = _errors(committed, same_sha_other_digest)
    assert any(error.startswith("$.server: half-matches the certified candidate") for error in errors)

    def same_digest_other_sha(d):
        _rehearsal(d)
        d["server"].update(image=f"ghcr.io/honua-io/honua-server@{digest}",
                           manifestUrl=f"https://ghcr.io/v2/honua-io/honua-server/manifests/{digest}")

    errors = _errors(committed, same_digest_other_sha)
    assert any(error.startswith("$.server: half-matches the certified candidate") for error in errors)


def test_server_candidate_drift_in_the_platform_manifest_is_detected(committed):
    def candidate_takes_rehearsal_digest(p):
        p["components"]["honua-server"]["digest"] = REHEARSAL_DIGEST

    errors = _errors(committed, _rehearsal, platform_mutate=candidate_takes_rehearsal_digest)
    assert any(error.startswith("$.server: half-matches the certified candidate") for error in errors)


def test_server_image_repository_and_manifest_url_are_bound(committed):
    errors = _errors(committed, lambda d: d["server"].update(image=d["server"]["image"].replace("honua-server@", "other@")))
    assert any("$.server.image: repository 'ghcr.io/honua-io/other' differs" in error for error in errors)
    errors = _errors(committed, lambda d: d["server"].update(manifestUrl=d["server"]["manifestUrl"][:-1] + "0"))
    assert any(error.startswith("$.server.manifestUrl: must be") for error in errors)


def test_ledger_lock_naming_the_server_digest_must_agree_on_the_commit(committed):
    digest = committed[0]["server"]["image"].split("@", 1)[1]
    ledger = {"platformLocks": {"sha256:" + "b" * 64: {"platformLock": {"components": {"honua-server": {
        "source": {"revision": "c" * 40}, "artifacts": [{"kind": "image", "digest": digest}]}}}}}}
    errors = _errors(committed, ledger=ledger)
    assert errors == [f"$.server.sourceSha: {committed[0]['server']['sourceSha']} disagrees with compatibility-ledger "
                      f"platform lock honua-server source revision {'c' * 40} for digest {digest}"]


@pytest.mark.parametrize(("section", "key", "field", "value"), [
    ("clients", "honua-admin", "version", "99.0.0"),
    ("clients", "honua-admin", "sourceSha", "0" * 40),
    ("clients", "honua-admin", "repository", "honua-io/honua-admin"),
    ("clients", "honua-sdk", "filename", "honua_sdk-0.1.11-py3-none-any2.whl"),
    ("alternativeClients", "honua-sdk-js", "integrity", "sha512-AAAA"),
    ("alternativeClients", "honua-mcp-server", "sourceSha", "1" * 40),
    ("alternativeClients", "honua-sdk-dotnet", "digest", "sha256:" + "2" * 64),
    ("alternativeClients", "honua-sdk-dotnet", "registry", "github-packages"),
    ("alternativeClients", "honua-sdk-js", "targets", ["node"]),
])
def test_every_copied_honua_identity_field_is_compared(committed, section, key, field, value):
    def drift(d):
        d[section][key][field] = value

    assert any(error.startswith(f"$.{section}.{key}.{field}: {value!r} drifted from platform-manifest.yaml clientArtifacts.")
               for error in _errors(committed, drift))


def test_unrecognized_rehearsal_still_requires_current_platform_client_pins(committed):
    current = committed[0]["clients"]["honua-admin"]["version"]

    def bump(p):
        p["clientArtifacts"]["honua-admin-python-wheel"]["version"] = "99.0.0"

    assert any(error.startswith(f"$.clients.honua-admin.version: {current!r} drifted")
               for error in _errors(committed, _rehearsal, platform_mutate=bump))


def test_honua_client_must_carry_its_source_identity(committed):
    errors = _errors(committed, lambda d: d["clients"]["honua-sdk"].pop("sourceSha"))
    assert any(error.startswith("$.clients.honua-sdk.sourceSha: required for a Honua client") for error in errors)


def test_unpinned_honua_client_fails_but_third_party_transport_does_not(committed):
    def add_unpinned(d):
        extra = copy.deepcopy(d["clients"]["mcp"])
        extra.update(package="honua-cli", filename="honua_cli-2.1.1-py3-none-any.whl",
                     downloadUrl="https://files.pythonhosted.org/packages/00/honua_cli-2.1.1-py3-none-any.whl",
                     metadataUrl="https://pypi.org/pypi/honua-cli/2.1.1/json")
        d["clients"]["honua-cli"] = extra

    assert _errors(committed, add_unpinned) == [
        "$.clients.honua-cli: Honua client pypi:honua-cli is not pinned in platform-manifest.yaml clientArtifacts"]
    assert not any("$.clients.mcp" in error for error in _errors(committed))


def test_pin_source_must_resolve(committed):
    errors = _errors(committed, lambda d: d["alternativeClients"]["honua-sdk-js"].update(
        pinSource="platform-manifest.yaml#clientArtifacts.honua-sdk-js-typo"))
    assert "$.alternativeClients.honua-sdk-js.pinSource: platform-manifest.yaml has no clientArtifacts.honua-sdk-js-typo" in errors


def test_pypi_urls_must_name_the_pinned_file_and_version(committed):
    document = committed[0]
    mcp_filename = document["clients"]["mcp"]["filename"]
    sdk_metadata = document["clients"]["honua-sdk"]["metadataUrl"]
    errors = _errors(committed, lambda d: d["clients"]["mcp"].update(
        downloadUrl=d["clients"]["mcp"]["downloadUrl"].replace(mcp_filename, "not-the-pinned-file.whl")))
    assert f"$.clients.mcp.downloadUrl: does not download '{mcp_filename}'" in errors
    errors = _errors(committed, lambda d: d["clients"]["honua-sdk"].update(
        metadataUrl="https://pypi.org/pypi/honua-sdk/0.0.0/json"))
    assert any(error.startswith(f"$.clients.honua-sdk.metadataUrl: must be {sdk_metadata!r}") for error in errors)


def test_client_listed_twice_fails(committed):
    def duplicate(d):
        d["alternativeClients"]["honua-sdk-python"] = {
            **{k: v for k, v in d["clients"]["honua-sdk"].items() if k in ("ecosystem", "package", "version", "digest", "repository", "sourceSha")},
            "publicationState": "published", "targets": ["python3"], "credentialsRequired": False,
            "pinSource": "platform-manifest.yaml#clientArtifacts.honua-sdk-python-wheel",
        }

    assert any(error.startswith("$.alternativeClients.honua-sdk-python: pypi:honua-sdk is already listed at $.clients.honua-sdk")
               for error in _errors(committed, duplicate))


def test_duplicate_json_keys_are_refused(tmp_path):
    path = tmp_path / "customer-install-manifest.json"
    path.write_text('{"schemaVersion": 1, "schemaVersion": 1}', encoding="utf-8")
    with pytest.raises(vcim.ManifestLoadError, match="duplicate JSON key 'schemaVersion'"):
        vcim.load_customer_manifest(path)
    assert vcim.main([str(path)]) == 2


def _advance_published_js(platform):
    platform["clientArtifacts"]["honua-sdk-js"].update(
        version="0.1.15", sourceSha="c6484209dda9b1533fefcae1b0e47d87b56414c2",
        filename="sdk-js-0.1.15.tgz",
        integrity="sha512-RCiqqRz7sG9qP1xLsLyGroRMhGEi1Nde5YRqYbfkSEbwTSjf1IfciVXgAZdEXz6HDZ/XrzofiK7LIHokgg5j+A==")
    platform["clientArtifacts"]["honua-mcp-server"].update(
        version="0.1.16", sourceSha="46ecd25a32ee2bfb7741ccc14ee5842c8824dd19",
        filename="mcp-server-0.1.16.tgz",
        integrity="sha512-7yeZUReqE0x6Rdb6Kh7/+3o0CXjCVP/ObPtG5Ay78XkqZgUb9mmguvQ1y4xjNm7YfSp4mW308Ol6ecdRZP3MBg==")


def test_preserved_rehearsal_matches_its_original_source_bytes(committed):
    binding = vcim.load_rehearsal_binding()
    assert binding["customerManifestSha256"] == hashlib.sha256(vcim.CUSTOMER_MANIFEST_PATH.read_bytes()).hexdigest()
    assert binding["customerManifestPath"] == "customer-install-manifest.json"
    assert binding["platformManifestPath"] == "platform-manifest.yaml"
    assert vcim.check_clients(committed[0], binding) == []


def test_preserved_rehearsal_survives_published_sdk_and_mcp_advance(committed):
    before = vcim.CUSTOMER_MANIFEST_PATH.read_bytes()
    assert _errors(committed, platform_mutate=_advance_published_js) == []
    assert vcim.CUSTOMER_MANIFEST_PATH.read_bytes() == before


def test_cli_reports_historical_binding_without_claiming_current_candidate(tmp_path, capsys):
    platform = vcim._load_yaml(vcim.PLATFORM_MANIFEST_PATH)
    _advance_published_js(platform)
    path = tmp_path / "advanced-platform.yaml"
    path.write_text(vcim.yaml.safe_dump(platform))
    assert vcim.main(["--platform-manifest", str(path)]) == 0
    output = capsys.readouterr().out
    assert "preserves the pre-cut client binding" in output
    assert vcim.REHEARSAL_SOURCE_REVISION in output
    assert "release qualification remain separate checks" in output


@pytest.mark.parametrize(("field", "value"), [
    ("version", "0.1.13"), ("sourceSha", "1" * 40), ("integrity", "sha512-AAAA"),
])
def test_altered_customer_identity_cannot_use_historical_binding(committed, field, value):
    errors = _errors(committed, lambda d: d["alternativeClients"]["honua-sdk-js"].update({field: value}),
                     platform_mutate=_advance_published_js)
    assert any(f"$.alternativeClients.honua-sdk-js.{field}:" in error for error in errors)


def test_customer_metadata_change_cannot_claim_preserved_rehearsal(committed):
    errors = _errors(committed, lambda d: d.update(verifiedAt="2026-10-11"),
                     platform_mutate=_advance_published_js)
    assert any("$.alternativeClients.honua-sdk-js.version:" in error for error in errors)


def test_release_candidate_never_falls_back_to_historical_client_pins(committed):
    errors = _errors(committed, lambda d: d.update(status="release-candidate", exactCandidateQualification=True),
                     platform_mutate=_advance_published_js)
    assert any("$.alternativeClients.honua-sdk-js.version:" in error for error in errors)
    assert any("$.alternativeClients.honua-mcp-server.version:" in error for error in errors)


@pytest.mark.parametrize("kind", ["missing", "tampered"])
def test_unavailable_or_altered_historical_record_fails_closed(committed, tmp_path, monkeypatch, kind):
    path = tmp_path / "binding.json"
    if kind == "tampered":
        binding = json.loads(vcim.REHEARSAL_BINDING_PATH.read_text())
        binding["clientArtifacts"]["honua-sdk-js"]["version"] = "99.0.0"
        path.write_text(json.dumps(binding))
    monkeypatch.setattr(vcim, "REHEARSAL_BINDING_PATH", path)
    errors = _errors(committed, platform_mutate=_advance_published_js)
    assert any("preserved rehearsal binding" in error for error in errors)
    assert any("$.alternativeClients.honua-sdk-js.version:" in error for error in errors)


def test_wrong_historical_source_is_refused_even_with_matching_record_hash(committed, tmp_path, monkeypatch):
    binding = json.loads(vcim.REHEARSAL_BINDING_PATH.read_text())
    binding["sourceRevision"] = "0" * 40
    path = tmp_path / "binding.json"
    path.write_text(json.dumps(binding))
    monkeypatch.setattr(vcim, "REHEARSAL_BINDING_PATH", path)
    monkeypatch.setattr(vcim, "REHEARSAL_BINDING_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    assert "preserved rehearsal binding has the wrong immutable source" in _errors(
        committed, platform_mutate=_advance_published_js)


@pytest.mark.parametrize("release", ["2026.1-rc.3", "2026.1-rc.4", "2026.1", "2027.1-rc.1", None])
@pytest.mark.parametrize("advance_clients", [False, True])
def test_preserved_rehearsal_expires_at_platform_mint(committed, release, advance_clients):
    def mint(platform):
        platform["platformRelease"] = release
        if advance_clients:
            _advance_published_js(platform)
    errors = _errors(committed, platform_mutate=mint)
    assert any("rebind the customer manifest" in error for error in errors)


def test_customer_install_doc_scopes_amd64_and_matches_current_pins():
    import re
    doc_path = vcim.PLATFORM_MANIFEST_PATH.parent / "docs" / "CUSTOMER-INSTALL.md"
    text = doc_path.read_text(encoding="utf-8")
    platform = vcim._load_yaml(vcim.PLATFORM_MANIFEST_PATH)
    customer = vcim.load_customer_manifest(vcim.CUSTOMER_MANIFEST_PATH)

    assert "2026.1 qualifies linux/amd64 only" not in text
    assert "linux/arm64" in text

    server = platform["components"]["honua-server"]
    server_tag = server["image"].rsplit(":", 1)[1]
    assert f"(`{server_tag}`, by digest)" in text
    assert f"HONUA_SERVER_IMAGE:-ghcr.io/honua-io/honua-server@{server['digest']}" in text

    dotnet_version = platform["clientArtifacts"]["honua-sdk-dotnet"]["version"]
    assert f"`Honua.Sdk` {dotnet_version}" in text
    assert f"dotnet add package Honua.Sdk --version {dotnet_version}" in text

    rehearsal_dotnet = customer["alternativeClients"]["honua-sdk-dotnet"]["version"]
    rehearsal_digest = customer["server"]["image"].split("@", 1)[1]
    assert re.search(rf"historical.*{re.escape(rehearsal_dotnet)}|{re.escape(rehearsal_dotnet)}.*historical", text, re.I)
    assert rehearsal_digest in text
