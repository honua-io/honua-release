#!/usr/bin/env python3
"""Complete the scanned bill of materials of a server image with its .NET packages, or say which are missing.

The server is compiled ahead of time into one binary, so an image scan finds operating system
packages and files but no NuGet package. The list comes from two places that must agree:

  - the CycloneDX statement the server's image build attests for this exact image digest, which is
    merged into the scanned file;
  - the NuGet lock file the image was restored from, read at the manifest's server commit. Every
    package it resolves must be in the merged file, at that version. A package the build uses but
    does not ship stays in the statement with the CycloneDX scope "excluded".

Usage: python3 tools/image_dependency_bom.py --manifest platform-manifest.yaml \
           --architecture amd64 --scan bom/server-image.cdx.json
Prints one line for the gate report. Exits 1 when the bill of materials is incomplete.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

import yaml

REPOSITORY = "honua-io/honua-server"
SIGNER_WORKFLOW = f"{REPOSITORY}/.github/workflows/nightly-container-build.yml"
CYCLONEDX_PREDICATE = "https://cyclonedx.org/bom"
RUNTIME_IDENTIFIERS = {"amd64": "linux-x64", "arm64": "linux-arm64"}
NUGET_PURL = re.compile(r"pkg:nuget/([^@?#]+)@([^?#]+)")
NAMED_IN_REPORT = 8


class IncompleteBom(Exception):
    pass


@dataclass(frozen=True)
class ServerImage:
    name: str
    digest: str
    source_sha: str
    lock_path: str

    @property
    def reference(self) -> str:
        return f"{self.name}@{self.digest}"


def pinned_image(manifest: dict, architecture: str) -> ServerImage:
    server = manifest["components"]["honua-server"]
    name = server["image"].split("@", 1)[0]
    if ":" in name.rsplit("/", 1)[-1]:
        name = name.rsplit(":", 1)[0]
    labels = (server.get("imageLabels") or {}).get("whenDeclared") or {}
    profile = labels.get("honua.store.profile", "postgis")
    return ServerImage(
        name, server["platformDigests"][architecture], server["sha"],
        f"eng/nuget-locks/honua-server.aot-{profile}.{RUNTIME_IDENTIFIERS[architecture]}.lock.json")


def _package(name: str, version: str) -> tuple[str, str]:
    return name.lower(), version.split("+", 1)[0].lower()


def locked_packages(lock: dict) -> dict[tuple[str, str], str]:
    """Every NuGet package the lock file resolves, keyed for comparison, with its display name."""
    packages = {_package(name, entry["resolved"]): f"{name} {entry['resolved']}"
                for framework in lock["dependencies"].values()
                for name, entry in framework.items() if entry["type"] != "Project"}
    if not packages:
        raise IncompleteBom("the server's NuGet lock file resolves no package")
    return packages


def nuget_components(components: list[dict]) -> dict[tuple[str, str], dict]:
    found = {}
    for component in components:
        match = NUGET_PURL.match(component.get("purl") or "")
        if match:
            found[_package(*map(unquote, match.groups()))] = component
    return found


def attested_components(verified: list[dict], digest: str) -> list[dict]:
    """Components of the verified CycloneDX statements about this image digest and no other."""
    components = []
    for entry in verified:
        statement = entry["verificationResult"]["statement"]
        subjects = {f"sha256:{subject['digest'].get('sha256')}" for subject in statement["subject"]}
        if statement["predicateType"] == CYCLONEDX_PREDICATE and digest in subjects:
            components += statement["predicate"].get("components") or []
    return components


def merge(scan: dict, attested: list[dict], digest: str) -> dict:
    described = ((scan.get("metadata") or {}).get("component") or {}).get("version")
    if described != digest:
        raise IncompleteBom(f"the scanned bill of materials describes {described}, not {digest}")
    present = nuget_components(scan["components"])
    added = [component for package, component in nuget_components(attested).items() if package not in present]
    return {**scan, "components": scan["components"] + added}


def require_locked_packages(bom: dict, locked: dict[tuple[str, str], str]) -> None:
    present = nuget_components(bom["components"])
    missing = sorted(name for package, name in locked.items() if package not in present)
    if not missing:
        return
    print("missing .NET packages:", *missing, sep="\n  ", file=sys.stderr)
    named = ", ".join(missing[:NAMED_IN_REPORT])
    more = f" and {len(missing) - NAMED_IN_REPORT} more" if len(missing) > NAMED_IN_REPORT else ""
    raise IncompleteBom(f"{len(missing)} of {len(locked)} locked .NET packages are missing: {named}{more}")


def _gh_json(*arguments: str):
    result = subprocess.run(["gh", *arguments], capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        print(result.stderr, file=sys.stderr)
        return None
    return json.loads(result.stdout)


def fetch_lock(image: ServerImage) -> dict:
    lock = _gh_json("api", "-H", "Accept: application/vnd.github.raw+json",
                    f"repos/{REPOSITORY}/contents/{image.lock_path}?ref={image.source_sha}")
    if lock is None:
        raise IncompleteBom(f"cannot read {image.lock_path} at server commit {image.source_sha}")
    return lock


def fetch_attested_components(image: ServerImage) -> list[dict]:
    """Empty when the image build attested no bill of materials: the packages are then reported missing."""
    verified = _gh_json(
        "attestation", "verify", f"oci://{image.reference}", "--repo", REPOSITORY,
        "--signer-workflow", SIGNER_WORKFLOW, "--source-digest", image.source_sha,
        "--predicate-type", CYCLONEDX_PREDICATE, "--format", "json")
    return attested_components(verified or [], image.digest)


def complete(scan_path: Path, image: ServerImage) -> str:
    locked = locked_packages(fetch_lock(image))
    bom = merge(json.loads(scan_path.read_text(encoding="utf-8")), fetch_attested_components(image), image.digest)
    scan_path.write_text(json.dumps(bom, indent=2) + "\n", encoding="utf-8")
    require_locked_packages(bom, locked)
    return f"{len(bom['components'])} components, all {len(locked)} locked .NET packages included"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--architecture", required=True, choices=sorted(RUNTIME_IDENTIFIERS))
    parser.add_argument("--scan", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        image = pinned_image(yaml.safe_load(args.manifest.read_text(encoding="utf-8")), args.architecture)
        print(complete(args.scan, image))
    except IncompleteBom as error:
        print(error)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        print(f"the .NET packages could not be checked: {type(error).__name__}: {error}".splitlines()[0])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
