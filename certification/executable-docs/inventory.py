#!/usr/bin/env python3
"""Inventory every fenced block of the public getting-started documents at their release revisions.

    python certification/executable-docs/inventory.py --write     # regenerate inventory.json
    python certification/executable-docs/inventory.py --check     # report drift from inventory.json

sources.json names the documents and the rule that selects each document's revision (the manifest's
client-artifact or component pin, the published npm package, or the default branch the public site
and samples are served from). This script never edits a document.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from blocks import extract  # noqa: E402
from execution_contexts import ContextError, compile_plan  # noqa: E402
from inputs import assigned_names, doc_id, load_vars, needs  # noqa: E402
import source_build  # noqa: E402

DEFAULT_SOURCES = HERE / "sources.json"
DEFAULT_INVENTORY = HERE / "inventory.json"
DEFAULT_VARS = HERE / "vars"
DELAYS = (0, 10, 30, 60, 120, 60)   # transient network errors retry for up to ~5 minutes


class InventoryError(RuntimeError):
    pass


def npm_provenance_commit(fetch: Callable[..., bytes], package: str, version: str, repo: str) -> str:
    """Commit attested for an npm publish that omitted gitHead.

    Trusted publishing records the workflow's resolved git commit in the registry's
    SLSA provenance and can leave gitHead unset. The commit counts only when the
    attested dependency is this document's repository. Zero or several commits fail closed.
    """
    if not version or not repo:
        return ""
    name = urllib.parse.quote(package, safe="@")
    ver = urllib.parse.quote(version, safe=".")
    url = f"https://registry.npmjs.org/-/npm/v1/attestations/{name}@{ver}"
    try:
        body = json.loads(fetch(url))
    except (InventoryError, json.JSONDecodeError, UnicodeError, TypeError):
        return ""
    found: list[str] = []
    source = f"git+https://github.com/{repo}@"
    for attestation in body.get("attestations") or []:
        if not isinstance(attestation, dict):
            continue
        payload = ((attestation.get("bundle") or {}).get("dsseEnvelope") or {}).get("payload")
        if not isinstance(payload, str) or not payload:
            continue
        try:
            padded = payload + "=" * (-len(payload) % 4)
            statement = json.loads(base64.b64decode(padded))
        except (json.JSONDecodeError, ValueError, UnicodeError, TypeError):
            continue
        build = ((statement.get("predicate") or {}).get("buildDefinition") or {})
        for dep in build.get("resolvedDependencies") or []:
            if not isinstance(dep, dict):
                continue
            uri = str(dep.get("uri") or "")
            commit = str((dep.get("digest") or {}).get("gitCommit") or "")
            if uri.startswith(source) and re.fullmatch(r"[0-9a-f]{40}", commit) and commit not in found:
                found.append(commit)
    if len(found) == 1:
        return found[0]
    return ""


def _get(url: str, *, accept: str | None = None, token: str | None = None) -> bytes:
    last: Exception | None = None
    for delay in DELAYS:
        time.sleep(delay)
        request = urllib.request.Request(url, headers={"User-Agent": "honua-executable-docs"})
        if accept:
            request.add_header("Accept", accept)
        if token and urllib.parse.urlparse(url).hostname in {"api.github.com", "raw.githubusercontent.com"}:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code in {404, 401}:
                raise InventoryError(f"GET {url}: HTTP {exc.code}") from exc
            last = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = exc
    raise InventoryError(f"GET {url} failed after retries: {last}")


class Resolver:
    """Resolves a document's revision rule and reads the document bytes at that revision."""

    def __init__(self, manifest: dict[str, Any], token: str | None = None,
                 fetch: Callable[..., bytes] = _get, checkout: Path = ROOT):
        self.manifest = manifest
        self.token = token
        self.fetch = fetch
        self.checkout = checkout
        self._branches: dict[str, str] = {}
        self._documents: dict[tuple[str, str], str] = {}

    def revision(self, document: dict[str, Any]) -> str:
        rule = document["revision"]
        if "clientArtifact" in rule:
            pin = self.manifest.get("clientArtifacts", {}).get(rule["clientArtifact"])
            if not pin or not pin.get("sourceSha"):
                raise InventoryError(f"{document['path']}: clientArtifacts.{rule['clientArtifact']}.sourceSha is unset")
            return str(pin["sourceSha"])
        if "component" in rule:
            sha = self.manifest.get("components", {}).get(rule["component"], {}).get("sha")
            if not sha:
                raise InventoryError(f"{document['path']}: components.{rule['component']}.sha is unset")
            return str(sha)
        if "npmPublished" in rule:
            name = urllib.parse.quote(rule["npmPublished"], safe="@")
            data = json.loads(self.fetch(f"https://registry.npmjs.org/{name}/latest"))
            if data.get("gitHead"):
                return str(data["gitHead"])
            # npm trusted publishing can omit gitHead. The registry attestation still
            # names the commit the publish workflow resolved.
            commit = npm_provenance_commit(self.fetch, rule["npmPublished"], str(data.get("version") or ""),
                                           document["repo"])
            if not commit:
                raise InventoryError(f"npm {rule['npmPublished']}@latest records no gitHead")
            return commit
        if rule.get("defaultBranch"):
            return self._default_branch_revision(document)
        if rule.get("checkout"):
            # The last commit that changed the document: stable across unrelated commits.
            sha = subprocess.run(["git", "-C", str(self.checkout), "log", "-1", "--format=%H", "--",
                                  document["path"]], check=True, capture_output=True, text=True).stdout.strip()
            if not sha:
                raise InventoryError(f"{document['path']}: not tracked in this checkout")
            return sha
        raise InventoryError(f"{document['path']}: unknown revision rule {rule}")

    def _default_branch_revision(self, document: dict[str, Any]) -> str:
        """The last commit that changed this file on the default branch.

        The branch tip moves on unrelated merges; those merges do not change the document.
        A document that runs from a checkout of its repository also executes the files under
        its cwd (lockfiles, project files), so its revision is the last commit under that
        cwd; an empty cwd is the whole repository.
        """
        repo = document["repo"]
        checkout = document.get("checkout")
        path = str(checkout.get("cwd") or "") if isinstance(checkout, dict) else document["path"]
        key = (repo, path)
        if key not in self._documents:
            if repo not in self._branches:
                meta = json.loads(self.fetch(f"https://api.github.com/repos/{repo}", token=self.token))
                self._branches[repo] = str(meta["default_branch"])
            branch = self._branches[repo]
            params = {"sha": branch, "per_page": 1}
            if path:
                params["path"] = path
            query = urllib.parse.urlencode(params)
            payload = json.loads(self.fetch(f"https://api.github.com/repos/{repo}/commits?{query}",
                                            token=self.token))
            sha = str(payload[0]["sha"]) if isinstance(payload, list) and payload else ""
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise InventoryError(f"{document['path']}: no commit on {repo} {branch}")
            self._documents[key] = sha
        return self._documents[key]

    def read(self, document: dict[str, Any], revision: str) -> str:
        if document["revision"].get("checkout"):
            return (self.checkout / document["path"]).read_text(encoding="utf-8")
        url = f"https://raw.githubusercontent.com/{document['repo']}/{revision}/{document['path']}"
        return self.fetch(url, token=self.token).decode("utf-8")


def require_source_build_blocks(document: dict[str, Any], revision: str, text: str) -> None:
    """A source-build opt-in still names its checkout blocks at this revision, so the runner can admit them."""
    if not document.get("sourceBuild"):
        return
    try:
        admitted = source_build.source_build_blocks(text)
    except ValueError as exc:
        raise InventoryError(f"{doc_id(document['repo'], document['path'])} at {revision[:12]}: {exc}") from exc
    if not admitted:
        raise InventoryError(f"{doc_id(document['repo'], document['path'])} at {revision[:12]}: "
                             f"{source_build.NO_SOURCE_BUILD_BLOCKS}; drop sourceBuild from sources.json")


def document_record(document: dict[str, Any], revision: str, text: str,
                    defined_before: set[str] | None = None) -> tuple[dict[str, Any], set[str]]:
    fmt = document.get("format", "markdown")
    blocks = extract(text, "html" if fmt == "html" else "markdown")
    try:
        plan = compile_plan(document, blocks)
    except ContextError as exc:
        raise InventoryError(str(exc)) from exc
    defined = set(defined_before or ())
    context_defined: dict[str, set[str]] = {}
    rows = []
    for block in blocks:
        row = block.record()
        current_defined = context_defined.setdefault(plan[block.index]["name"], set()) if block.index in plan else defined
        if block.intent in {"run", "compile", "file"}:
            need = needs(block, current_defined)
            if any(need.values()):
                row["needs"] = {k: v for k, v in need.items() if v}
        current_defined.update(assigned_names(block, current_defined))
        rows.append(row)
    host = "github.com"
    record = {
        "id": doc_id(document["repo"], document["path"]),
        "repo": document["repo"],
        "path": document["path"],
        "revision": revision,
        "revisionRule": document["revision"],
        "url": f"https://{host}/{document['repo']}/blob/{revision}/{document['path']}",
        "runtime": document["runtime"],
        "docker": bool(document.get("docker")),
        "session": document.get("session"),
        "checkout": document.get("checkout"),
        "blocks": rows,
    }
    return record, defined


def unbound_substitutions(table: dict[str, Any], text: str) -> list[str]:
    """Name substituted values that no key binds in the document text any more.

    The runner's replace is silent when its key is absent, so a stale key would run the page's own
    image or URL instead of the candidate's. A value may list alternate keys (release-channel
    spellings); one of them must still appear.
    """
    keys_by_value: dict[str, list[str]] = {}
    for key, entry in table.items():
        keys_by_value.setdefault(str(entry["value"]), []).append(key)
    return [f"no substitute key for {value} is in the document (tried {', '.join(repr(k) for k in keys)})"
            for value, keys in keys_by_value.items() if not any(k in text for k in keys)]


def build(sources: dict[str, Any], resolver: Resolver, vars_dir: Path | None = None) -> dict[str, Any]:
    documents = []
    unbound: list[str] = []
    session_env: dict[str, set[str]] = {}
    for document in sources["documents"]:
        revision = resolver.revision(document)
        text = resolver.read(document, revision)
        require_source_build_blocks(document, revision, text)
        if vars_dir is not None:
            ident = doc_id(document["repo"], document["path"])
            unbound += [f"{ident} at {revision[:12]}: {problem}"
                        for problem in unbound_substitutions(load_vars(vars_dir, ident)["substitute"], text)]
        session = document.get("session")
        record, defined = document_record(document, revision, text, session_env.get(session) if session else None)
        if session:
            session_env[session] = defined
        documents.append(record)
    if unbound:
        raise InventoryError("; ".join(unbound))
    counts: dict[str, int] = {}
    for record in documents:
        for row in record["blocks"]:
            counts[row["intent"]] = counts.get(row["intent"], 0) + 1
    return {
        "schemaVersion": 1,
        "platformRelease": resolver.manifest.get("platformRelease"),
        "documents": documents,
        "outOfScope": sources.get("outOfScope", []),
        "summary": {"documents": len(documents), "blocks": sum(counts.values()),
                    "byIntent": dict(sorted(counts.items()))},
    }


def content_drift(committed: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """Report document-set, code and execution-metadata changes that block admission."""
    out = []
    old = {d["id"]: d for d in committed.get("documents", [])}
    for doc in current["documents"]:
        prior = old.pop(doc["id"], None)
        if prior is None:
            out.append(f"{doc['id']}: not in the committed inventory")
            continue
        before = [{k: v for k, v in b.items() if k != "line"} for b in prior["blocks"]]
        after = [{k: v for k, v in b.items() if k != "line"} for b in doc["blocks"]]
        if before != after:
            out.append(f"{doc['id']}: blocks changed ({len(before)} -> {len(after)})")
    out.extend(f"{name}: no longer a declared document" for name in old)
    return out


def drift(committed: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """Report revision provenance together with blocking inventory changes."""
    old = {doc["id"]: doc for doc in committed.get("documents", [])}
    revisions = [f"{doc['id']}: revision {old[doc['id']]['revision'][:12]} -> {doc['revision'][:12]}"
                 for doc in current["documents"]
                 if doc["id"] in old and old[doc["id"]]["revision"] != doc["revision"]]
    return revisions + content_drift(committed, current)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCES)
    parser.add_argument("--manifest", type=Path, default=ROOT / "platform-manifest.yaml")
    parser.add_argument("--inventory", type=Path, default=DEFAULT_INVENTORY)
    parser.add_argument("--vars-dir", type=Path, default=DEFAULT_VARS)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="regenerate the committed inventory")
    mode.add_argument("--check", action="store_true", help="print all drift; exit 1 on block or document-set changes")
    mode.add_argument("--print", dest="print_", action="store_true", help="print the live inventory")
    args = parser.parse_args()
    sources = json.loads(args.sources.read_text(encoding="utf-8"))
    manifest = yaml.safe_load(args.manifest.read_text(encoding="utf-8"))
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    try:
        current = build(sources, Resolver(manifest, token=token), args.vars_dir)
    except InventoryError as exc:
        print(f"inventory error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(current, indent=2) + "\n"
    if args.print_:
        print(text, end="")
        return 0
    if args.write:
        args.inventory.write_text(text, encoding="utf-8")
        print(f"wrote {args.inventory}: {current['summary']}")
        return 0
    committed = json.loads(args.inventory.read_text(encoding="utf-8"))
    changes = drift(committed, current)
    for line in changes:
        print(line)
    return 1 if content_drift(committed, current) else 0


if __name__ == "__main__":
    raise SystemExit(main())
