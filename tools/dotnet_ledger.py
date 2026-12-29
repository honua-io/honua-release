"""Read the .NET SDK operation ledger at an exact revision, including generated ledgers."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import subprocess
import sys
import zipfile

REPOSITORY = "honua-io/honua-sdk-dotnet"
LEDGER = "sdk-certification.v1.json"
PATH = f"contracts/{LEDGER}"
ARTIFACT = "sdk-coverage-v1"


def api(endpoint: str) -> bytes:
    return subprocess.run(
        ["gh", "api", f"repos/{REPOSITORY}/{endpoint}"], stdout=subprocess.PIPE, check=True
    ).stdout


def extract(data: bytes, digest: str, revision: str) -> bytes:
    if digest != "sha256:" + hashlib.sha256(data).hexdigest():
        raise ValueError("SDK artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        def read(name: str, limit: int) -> bytes:
            if archive.namelist().count(name) != 1 or archive.getinfo(name).file_size > limit:
                raise ValueError(f"missing, duplicate or oversized artifact entry {name}")
            return archive.read(name)

        if read("source-revision.txt", 128).strip() != revision.encode():
            raise ValueError("SDK artifact source revision mismatch")
        ledger = read(LEDGER, 16 * 1024 * 1024)
        declaration = json.loads(ledger)
        if (not isinstance(declaration, dict) or declaration.get("sourceRepository") != REPOSITORY
                or declaration.get("schemaVersion") != "1.0.0"
                or not isinstance(declaration.get("operations"), list) or not declaration["operations"]):
            raise ValueError("invalid SDK operation ledger")
        return ledger


def fetch(revision: str) -> bytes:
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("expected a full .NET commit SHA")
    # A missing file and an unsuccessful network request must be distinguishable.
    tree = json.loads(api(f"git/trees/{revision}?recursive=1"))
    if tree["truncated"]:
        raise ValueError("incomplete SDK source tree")
    for entry in tree["tree"]:
        if entry["path"] == PATH:
            data = api(f"git/blobs/{entry['sha']}")
            ledger = base64.b64decode(json.loads(data)["content"])
            if hashlib.sha1(f"blob {len(ledger)}\0".encode() + ledger).hexdigest() != entry["sha"]:
                raise ValueError("SDK source blob mismatch")
            return ledger

    runs = json.loads(api(
        f"actions/workflows/ci.yml/runs?branch=trunk&event=push&status=success&head_sha={revision}"
    ))
    for run in runs["workflow_runs"]:
        if (run["head_sha"] != revision or run["head_branch"] != "trunk"
                or run["event"] != "push" or run["conclusion"] != "success"
                or run["head_repository"]["full_name"] != REPOSITORY):
            continue
        artifacts = json.loads(api(f"actions/runs/{run['id']}/artifacts?name={ARTIFACT}"))
        current = [a for a in artifacts["artifacts"] if a["name"] == ARTIFACT and not a["expired"]]
        if len(current) > 1:
            raise ValueError("ambiguous SDK coverage artifact")
        if current:
            artifact = current[0]
            data = api(f"actions/artifacts/{artifact['id']}/zip")
            return extract(data, artifact["digest"], revision)
    raise ValueError(f"no successful trunk CI artifact for .NET revision {revision}")


if __name__ == "__main__":
    sys.stdout.buffer.write(fetch(sys.argv[1]))
