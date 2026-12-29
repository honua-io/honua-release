#!/usr/bin/env python3
"""Verify that manifest client pins identify the exact published package bytes."""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from email.parser import Parser
from pathlib import Path
from xml.etree import ElementTree

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


class VerificationError(ValueError):
    """A published package does not match its manifest identity or integrity pin."""


class _CrossOriginAuthStripRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):  # noqa: ANN001
        redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
        if redirected and urllib.parse.urlparse(request.full_url).hostname != urllib.parse.urlparse(newurl).hostname:
            redirected.remove_header("Authorization")
        return redirected


class RegistryUnavailable(VerificationError):
    """The registry kept answering 5xx/429 or could not be reached after bounded retries.

    This is an outage, not evidence about the package: it never counts as a provenance refusal.
    A 404 or any other 4xx answer, or bytes that fail verification, stays a VerificationError.
    """

    outcome = "transient-registry-unavailable"


# Backoff before each attempt (seconds). Run 39630172050 refused the night on a single PyPI
# integrity 503 ("Backend is unhealthy"); run 39715081784 then stopped as transient on npm 502s that answered about half
# the time for minutes; eight bounded attempts (about 4 minutes) ride out that kind of brownout.
REQUEST_DELAYS = (0, 5, 10, 20, 30, 45, 60, 90)
_TRANSIENT_HTTP = frozenset({429, 500, 502, 503, 504})
_sleep = time.sleep


def _open(url: str, headers: dict) -> bytes:
    opener = urllib.request.build_opener(_CrossOriginAuthStripRedirect())
    with opener.open(urllib.request.Request(url, headers=headers), timeout=60) as response:
        return response.read()


def _request(url: str, *, token: str | None = None) -> bytes:
    headers = {"Accept": "*/*", "User-Agent": "honua-release-pin-verifier"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    last: Exception | None = None
    for delay in REQUEST_DELAYS:
        if delay:
            _sleep(delay)
        try:
            return _open(url, headers)
        except urllib.error.HTTPError as exc:
            if exc.code not in _TRANSIENT_HTTP:
                raise VerificationError(f"published artifact is unreachable at {url}: {exc}") from exc
            last = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as exc:
            last = exc
    raise RegistryUnavailable(
        f"{RegistryUnavailable.outcome}: registry did not answer {url} after "
        f"{len(REQUEST_DELAYS)} attempts: {last}") from last


def _request_json(url: str, *, token: str | None = None) -> dict:
    try:
        data = _request(url, token=token)
        value = json.loads(gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data)
    except json.JSONDecodeError as exc:
        raise VerificationError(f"registry returned invalid JSON for {url}") from exc
    if not isinstance(value, dict):
        raise VerificationError(f"registry returned a non-object response for {url}")
    return value


def _sha256_pin(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def published_document_sha256(url: str) -> str:
    """The sha256 of a file named by its GitHub page at an immutable commit."""
    match = re.fullmatch(r"https://github\.com/(honua-io/[\w.-]+)/blob/([0-9a-f]{40}/.+)", url)
    if not match:
        raise VerificationError(f"document is not pinned to a commit: {url}")
    return _sha256_pin(_request(f"https://raw.githubusercontent.com/{match.group(1)}/{match.group(2)}"))


def _sha512_sri(data: bytes) -> str:
    encoded = base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")
    return f"sha512-{encoded}"


def _normalise_package_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _verify_npm_archive(data: bytes, package: str, version: str) -> None:
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            names = set(archive.getnames())
            package_json = archive.extractfile("package/package.json")
            if package_json is None:
                raise VerificationError(f"npm package {package}@{version} has no package/package.json")
            metadata = json.load(package_json)
            if metadata.get("name") != package or str(metadata.get("version")) != version:
                raise VerificationError(f"npm package metadata does not match {package}@{version}")
            bins = metadata.get("bin") or {}
            if isinstance(bins, str):
                bins = {package.rsplit("/", 1)[-1]: bins}
            for command, target in bins.items():
                member = f"package/{str(target).lstrip('./')}"
                if member not in names:
                    raise VerificationError(f"npm package {package}@{version} bin {command!r} targets missing {target!r}")
    except (tarfile.TarError, KeyError, json.JSONDecodeError) as exc:
        raise VerificationError(f"npm package {package}@{version} is not a valid package tarball") from exc


def _verify_wheel(data: bytes, package: str, version: str) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            metadata_files = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
            if len(metadata_files) != 1:
                raise VerificationError(f"wheel {package}=={version} must contain exactly one METADATA file")
            metadata = Parser().parsestr(archive.read(metadata_files[0]).decode("utf-8"))
    except (zipfile.BadZipFile, UnicodeDecodeError) as exc:
        raise VerificationError(f"wheel {package}=={version} is not a valid wheel") from exc
    if _normalise_package_name(metadata.get("Name", "")) != _normalise_package_name(package):
        raise VerificationError(f"wheel project name does not match {package!r}")
    if metadata.get("Version") != version:
        raise VerificationError(f"wheel version does not match {version!r}")


def _verify_nuget(data: bytes, package: str, version: str) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            nuspecs = [name for name in archive.namelist() if name.lower().endswith(".nuspec")]
            if len(nuspecs) != 1:
                raise VerificationError(f"NuGet package {package}@{version} must contain exactly one .nuspec")
            root = ElementTree.fromstring(archive.read(nuspecs[0]))
    except (zipfile.BadZipFile, ElementTree.ParseError) as exc:
        raise VerificationError(f"NuGet package {package}@{version} is not a valid .nupkg") from exc
    fields = {element.tag.rsplit("}", 1)[-1]: (element.text or "") for element in root.iter()}
    if fields.get("id") != package or fields.get("version") != version:
        raise VerificationError(f"NuGet package metadata does not match {package}@{version}")


def _verify_npm(name: str, artifact: dict) -> tuple[str, str]:
    package = str(artifact["package"])
    version = str(artifact["version"])
    expected = str(artifact.get("integrity", ""))
    encoded = urllib.parse.quote(package, safe="")
    metadata = _request_json(f"https://registry.npmjs.org/{encoded}/{urllib.parse.quote(version, safe='')}")
    git_head = metadata.get("gitHead")
    if git_head is not None and git_head != artifact.get("sourceSha"):
        raise VerificationError(f"{name}: npm registry gitHead does not match the manifest sourceSha")
    dist = metadata.get("dist") or {}
    if dist.get("integrity") != expected:
        raise VerificationError(f"{name}: npm registry integrity does not match the manifest")
    tarball_url = str(dist.get("tarball", ""))
    if not tarball_url.startswith("https://registry.npmjs.org/"):
        raise VerificationError(f"{name}: npm registry returned an untrusted tarball URL")
    data = _request(tarball_url)
    if _sha512_sri(data) != expected:
        raise VerificationError(f"{name}: downloaded npm bytes do not match manifest integrity")
    _verify_npm_archive(data, package, version)
    if git_head is None:
        _verify_npm_provenance(name, artifact, data)
    return f"npm:{package}@{version}", _sha256_pin(data)



def _verify_npm_provenance(name: str, artifact: dict, data: bytes) -> None:
    """Missing gitHead is admissible only with the exact publisher's verified npm bundle.

    A decoded envelope is an untrusted claim until gh verifies its signature, certificate,
    transparency log, package bytes, repository, source, workflow and release ref together.
    Conflicting registry gitHead never reaches this fallback.
    """
    from mint_nightly_lock import JS_PUBLISHERS, signer_workflow, verify_publisher_bundle

    package, version = str(artifact['package']), str(artifact['version'])
    repository = 'honua-io/honua-sdk-js'
    publisher = JS_PUBLISHERS.get(package)
    if publisher is None or str(artifact.get('repository', '')).removeprefix('https://github.com/') != repository:
        raise VerificationError(f'{name}: missing npm gitHead has no allowlisted publisher source fallback')
    ref = f'refs/tags/{publisher.tag_prefix}{version}'
    workflow = signer_workflow({}, {'coordinate': package}, repository)
    predicate_type = 'https://slsa.dev/provenance/v1'
    response = _request_json('https://registry.npmjs.org/-/npm/v1/attestations/'
        + urllib.parse.quote(package, safe='') + '@' + urllib.parse.quote(version, safe=''))
    rows = response.get('attestations')
    if not isinstance(rows, list):
        raise VerificationError(f'{name}: npm publisher attestations are missing')
    bundles = [row.get('bundle') for row in rows if isinstance(row, dict)
               and row.get('predicateType') == predicate_type]
    if len(bundles) != 1 or not isinstance(bundles[0], dict):
        raise VerificationError(f'{name}: exactly one npm SLSA publisher bundle is required')
    bundle = bundles[0]
    try:
        statement = json.loads(base64.b64decode(bundle['dsseEnvelope']['payload'], validate=True))
        build = statement['predicate']['buildDefinition']
        expected_subject = {'name': f'pkg:npm/{urllib.parse.quote(package, safe="/")}@{version}',
                            'digest': {'sha512': hashlib.sha512(data).hexdigest()}}
        if statement.get('_type') != 'https://in-toto.io/Statement/v1' or statement.get('predicateType') != predicate_type:
            raise ValueError('statement type or predicate mismatch')
        if statement.get('subject') != [expected_subject]:
            raise ValueError('package subject mismatch')
        if build.get('buildType') != 'https://slsa-framework.github.io/github-actions-buildtypes/workflow/v1':
            raise ValueError('publisher build type mismatch')
        if build['externalParameters']['workflow'] != {'ref': ref,
                'repository': f'https://github.com/{repository}', 'path': workflow.removeprefix(f'{repository}/')}:
            raise ValueError('publisher workflow or release ref mismatch')
        if build['internalParameters']['github']['event_name'] not in publisher.events:
            raise ValueError('publisher event mismatch')
        if build.get('resolvedDependencies') != [{'uri': f'git+https://github.com/{repository}@{ref}',
                'digest': {'gitCommit': artifact['sourceSha']}}]:
            raise ValueError('publisher source mismatch')
        if statement['predicate']['runDetails']['builder']['id'] != 'https://github.com/actions/runner/github-hosted':
            raise ValueError('publisher runner mismatch')
        verify_publisher_bundle(data, bundle, {'coordinate': package, 'sourceRevision': artifact['sourceSha'],
            'signerWorkflow': workflow, 'sourceRef': ref, 'digestAlgorithm': 'sha512',
            'denySelfHosted': True}, repository, predicate_type)
    except (KeyError, TypeError, ValueError, subprocess.CalledProcessError) as exc:
        raise VerificationError(f'{name}: npm publisher provenance verification failed: {exc}') from exc

def _pypi_published_source(name: str, artifact: dict) -> str:
    """Bind PyPI's registry-validated publish attestation to bytes and source.

    Trust PyPI over HTTPS for certificate/log validation, as for registry digests.
    Also verify the envelope signature before reading Fulcio source extensions.
    """
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    parts = [urllib.parse.quote(str(artifact[key]), safe="") for key in ("package", "version", "filename")]
    provenance = _request_json("https://pypi.org/integrity/" + "/".join(parts) + "/provenance")
    revisions = set()
    try:
        for bundle in provenance.get("attestation_bundles", []):
            publisher = bundle["publisher"]
            if publisher["kind"] != "GitHub" or publisher["repository"] != artifact["repository"]:
                raise ValueError("publisher repository mismatch")
            for attestation in bundle["attestations"]:
                envelope = attestation["envelope"]
                payload = base64.b64decode(envelope["statement"], validate=True)
                statement = json.loads(payload)
                if statement["predicateType"] != "https://docs.pypi.org/attestations/publish/v1":
                    continue
                if statement["_type"] != "https://in-toto.io/Statement/v1" or statement["subject"] != [
                    {"name": artifact["filename"], "digest": {"sha256": artifact["digest"].removeprefix("sha256:")}}
                ]:
                    raise ValueError("attestation subject mismatch")
                certificate = x509.load_der_x509_certificate(base64.b64decode(
                    attestation["verification_material"]["certificate"], validate=True))
                pae = b"DSSEv1 28 application/vnd.in-toto+json " + str(len(payload)).encode() + b" " + payload
                certificate.public_key().verify(base64.b64decode(envelope["signature"], validate=True),
                                                pae, ec.ECDSA(hashes.SHA256()))
                def extension(number):
                    value = certificate.extensions.get_extension_for_oid(
                        x509.ObjectIdentifier(f"1.3.6.1.4.1.57264.1.{number}")).value.value
                    # Fulcio encodes these short fields as DER UTF8String.
                    if len(value) < 2 or value[:2] != bytes([12, len(value) - 2]):
                        raise ValueError("invalid source extension")
                    return value[2:].decode("utf-8")
                if extension(12) != "https://github.com/" + artifact["repository"]:
                    raise ValueError("certificate repository mismatch")
                revision = extension(13)
                if not re.fullmatch(r"[0-9a-f]{40}", revision):
                    raise ValueError("invalid source revision")
                revisions.add(revision)
    except (KeyError, TypeError, ValueError, AttributeError, x509.ExtensionNotFound, InvalidSignature) as exc:
        raise VerificationError(f"{name}: invalid PyPI provenance: {exc}") from exc
    if len(revisions) != 1:
        raise VerificationError(f"{name}: PyPI provenance is absent or ambiguous")
    return revisions.pop()


def _pypi_source(name: str, artifact: dict) -> str:
    source = _pypi_published_source(name, artifact)
    if source != artifact["sourceSha"]:
        raise VerificationError(f"{name}: PyPI provenance does not match manifest sourceSha")
    return source


def _verify_pypi(name: str, artifact: dict) -> tuple[str, str]:
    package = str(artifact["package"])
    version = str(artifact["version"])
    filename = str(artifact.get("filename", ""))
    expected = str(artifact.get("digest", ""))
    metadata = _request_json(
        f"https://pypi.org/pypi/{urllib.parse.quote(package, safe='')}/{urllib.parse.quote(version, safe='')}/json"
    )
    matches = [row for row in metadata.get("urls", []) if row.get("filename") == filename]
    if len(matches) != 1:
        raise VerificationError(f"{name}: PyPI does not publish exactly one {filename!r}")
    row = matches[0]
    if f"sha256:{(row.get('digests') or {}).get('sha256', '')}" != expected:
        raise VerificationError(f"{name}: PyPI digest does not match the manifest")
    url = str(row.get("url", ""))
    if urllib.parse.urlparse(url).hostname not in {"files.pythonhosted.org", "pypi.org"}:
        raise VerificationError(f"{name}: PyPI returned an untrusted download URL")
    data = _request(url)
    if _sha256_pin(data) != expected:
        raise VerificationError(f"{name}: downloaded wheel bytes do not match manifest digest")
    _verify_wheel(data, package, version)
    return f"pypi:{package}=={version}:{filename}", _pypi_source(name, artifact)


def _verify_nuget_package(name: str, artifact: dict, github_token: str | None) -> str:
    if artifact.get("registry") == "nuget.org":
        package = str(artifact["package"])
        version = str(artifact["version"])
        package_part = urllib.parse.quote(package.lower(), safe="")
        version_part = urllib.parse.quote(version.lower(), safe="")
        metadata = _request_json(
            f"https://api.nuget.org/v3/registration5-gz-semver2/{package_part}/{version_part}.json"
        )
        catalog_url = str(metadata.get("catalogEntry", ""))
        if not catalog_url.startswith("https://api.nuget.org/v3/catalog0/"):
            raise VerificationError(f"{name}: NuGet returned an untrusted catalog URL")
        catalog = _request_json(catalog_url)
        if metadata.get("listed") is not True or catalog.get("listed") is not True:
            raise VerificationError(f"{name}: NuGet package is not listed")
        if catalog.get("id") != package or catalog.get("version") != version:
            raise VerificationError(f"{name}: NuGet catalog identity does not match the manifest")
        filename = f"{package_part}.{version_part}.nupkg"
        url = f"https://api.nuget.org/v3-flatcontainer/{package_part}/{version_part}/{filename}"
        if metadata.get("packageContent") != url or artifact.get("filename") != filename:
            raise VerificationError(f"{name}: NuGet filename does not match the manifest")
        data = _request(url)
        if _sha256_pin(data) != artifact.get("digest"):
            raise VerificationError(f"{name}: downloaded NuGet bytes do not match manifest digest")
        package_hash = base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")
        if catalog.get("packageHashAlgorithm") != "SHA512" or catalog.get("packageHash") != package_hash:
            raise VerificationError(f"{name}: downloaded NuGet bytes do not match registry package hash")
        expected_repo = f"https://github.com/{artifact['repository']}"
        repository = catalog.get("repository") or {}
        if repository.get("commit") != artifact.get("sourceSha") or repository.get("url") != expected_repo:
            raise VerificationError(f"{name}: NuGet catalog repository commit does not match the manifest")
        _verify_nuget(data, package, version)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            nuspec = next(path for path in archive.namelist() if path.lower().endswith(".nuspec"))
            root = ElementTree.fromstring(archive.read(nuspec))
        repositories = [row for row in root.iter() if row.tag.rsplit("}", 1)[-1] == "repository"]
        if len(repositories) != 1 or repositories[0].get("commit") != artifact.get("sourceSha") or repositories[0].get("url") != expected_repo:
            raise VerificationError(f"{name}: NuGet archive repository commit does not match the manifest")
        return f"nuget:{package}@{version}"
    if artifact.get("registry") != "github-packages":
        raise VerificationError(f"{name}: unsupported NuGet registry {artifact.get('registry')!r}")
    if not github_token:
        raise VerificationError(f"{name}: GITHUB_TOKEN is required to download GitHub Packages bytes")
    package = str(artifact["package"])
    version = str(artifact["version"])
    expected = str(artifact.get("digest", ""))
    repository = str(artifact.get("repository", ""))
    owner = repository.split("/", 1)[0]
    owner_part = urllib.parse.quote(owner, safe="")
    package_part = urllib.parse.quote(package, safe="")
    version_part = urllib.parse.quote(version, safe="")
    filename_part = urllib.parse.quote(f"{package}.{version}.nupkg", safe="")
    url = f"https://nuget.pkg.github.com/{owner_part}/download/{package_part}/{version_part}/{filename_part}"
    data = _request(url, token=github_token)
    if _sha256_pin(data) != expected:
        raise VerificationError(f"{name}: downloaded NuGet bytes do not match manifest digest")
    _verify_nuget(data, package, version)
    return f"nuget:{package}@{version}"


def verify_manifest(manifest: dict, *, github_token: str | None = None,
                    include_identities: bool = False, ecosystem: str | None = None) -> list[str] | dict[str, dict]:
    """Verify all required packages, optionally returning their lock artifact identities.

    SHA-256 for npm is computed from the same downloaded bytes whose SHA-512 SRI
    was checked. The other ecosystems' digest pins are checked against their bytes.
    No identity is returned until every required package has passed verification.
    """
    artifacts = manifest.get("clientArtifacts") or {}
    if not isinstance(artifacts, dict) or not artifacts:
        raise VerificationError("clientArtifacts must be a non-empty mapping")
    if ecosystem is not None:
        if ecosystem not in {'npm', 'pypi', 'nuget'}:
            raise VerificationError(f'unsupported ecosystem scope {ecosystem!r}')
        artifacts = {name: artifact for name, artifact in artifacts.items()
                     if isinstance(artifact, dict) and artifact.get('ecosystem') == ecosystem
                     and artifact.get('required', True) is not False}
        if not artifacts:
            raise VerificationError(f'no client artifacts selected for ecosystem {ecosystem}')
    verified = []
    identities = {}
    for name, artifact in sorted(artifacts.items()):
        if not isinstance(artifact, dict):
            raise VerificationError(f"{name}: client artifact must be a mapping")
        if artifact.get("required", True) is False:
            continue
        if artifact.get("publicationState") not in {"published", "promoted"}:
            raise VerificationError(f"{name}: required client artifact is not published/promoted")
        source = artifact.get("sourceSha")
        if not isinstance(source, str) or not re.fullmatch(r"[0-9a-f]{40}", source):
            raise VerificationError(f"{name}: sourceSha must be an immutable revision")
        artifact_ecosystem = artifact.get("ecosystem")
        if artifact_ecosystem == "npm":
            coordinate, digest = _verify_npm(name, artifact)
            verified.append(coordinate)
        elif artifact_ecosystem == "pypi":
            coordinate, source = _verify_pypi(name, artifact)
            verified.append(coordinate)
            digest = artifact["digest"]
        elif artifact_ecosystem == "nuget":
            verified.append(_verify_nuget_package(name, artifact, github_token))
            digest = artifact["digest"]
        else:
            raise VerificationError(f"{name}: unsupported ecosystem {artifact_ecosystem!r}")
        identities[name] = {"version": str(artifact["version"]), "sourceRevision": source,
                            "sha256": digest}
    return identities if include_identities else verified


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", default=str(REPO_ROOT / "platform-manifest.yaml"))
    parser.add_argument("--github-token-env", default="GITHUB_TOKEN")
    parser.add_argument("--ecosystem", choices=["npm", "pypi", "nuget"],
                        help="Verify only this ecosystem; default verifies the full required package set")
    args = parser.parse_args(argv)
    manifest = yaml.safe_load(Path(args.manifest).read_text(encoding="utf-8")) or {}
    try:
        verified = verify_manifest(manifest, github_token=os.environ.get(args.github_token_env), ecosystem=args.ecosystem)
    except RegistryUnavailable as exc:
        print(f"TRANSIENT {exc}")
        return 75
    except VerificationError as exc:
        print(f"ERROR {exc}")
        return 1
    for identity in verified:
        print(f"OK    {identity}")
    if args.ecosystem:
        print(f"SCOPE {args.ecosystem}-only; full platform package verification was not requested")
        print(f"OK    verified {len(verified)} required published {args.ecosystem} client artifact(s)")
    else:
        print(f"OK    verified {len(verified)} required published client artifact(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
