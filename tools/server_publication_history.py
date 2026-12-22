#!/usr/bin/env python3
"""Enumerate the server publisher's complete release history; never infer a missing floor.

#233 needs, for every capability an SDK requires, the earliest server version that
implements it. When `honua-io/honua-server` has no published version, there is no earlier
server release to name. Non-versioned dispatch anchors may exist, but the introduction floor
for every capability in the first release is that release itself.

Asserting "no prior publication" needs evidence, so this tool records the *complete*
enumeration of the publisher's tag and release namespaces at an observed default-branch SHA
and refuses to accept a receipt that reports a publication. A version tag or release means some
capability may predate the candidate, and per-capability introduction evidence is required
instead. The receipt is read-only input; it never certifies a pairing and never invents a
number.

One kind of tag is not a publication: the release program's own dispatch anchors,
`nightly-candidate-<sha7>` and `nightly-candidate/<sha40>`. The nightly creates them on
honua-server so that gated workflows can run at a non-head trunk commit (nightly-container-build,
capacity-soak-candidate, the DR drill and the attestation signer identity). Their name is the
commit they point at and carries no version, so no capability can be "introduced in" one and no
floor can name one. The receipt records each anchor with the commit it resolves to, and an anchor
whose name does not match that commit, or any GitHub release (even on an anchor), still withdraws
the model.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any

SCHEMA = "honua.server-publication-history/v1"
ISSUE = "honua-io/honua-release#233"
REPOSITORY = "honua-io/honua-server"
# Every namespace a released server identity could occupy. All three must be enumerated:
# a release can exist without a git tag object, and a tag can exist without a release.
ENDPOINTS = ("tags", "releases", "git/refs/tags")
SHA = re.compile(r"^[0-9a-f]{40}$")
# The exact anchor names the release program's producers create; nothing looser.
DISPATCH_ANCHOR = re.compile(r"^nightly-candidate(?:-([0-9a-f]{7})|/([0-9a-f]{40}))$")
TIMESTAMP = "%Y-%m-%dT%H:%M:%SZ"
CLOCK_SKEW = timedelta(minutes=5)
LIVE_READING_WINDOW = timedelta(hours=1)  # covers the retries of a slow enumeration
ROOT = Path(__file__).resolve().parents[1]
RECEIPT = ROOT / "certification/sources/server-publication-history.v1.json"


# GitHub serves an empty git ref namespace as HTTP 404 rather than an empty array. That is a
# documented emptiness answer for the ref-listing endpoint only; the collection endpoints must
# answer 200, so a 404 from them is an unreadable namespace and stays an error.
EMPTY_NAMESPACE = "http-404-empty-ref-namespace"
REF_NAMESPACE_ENDPOINT = "git/refs/tags"


def _api(path: str, *, allow_empty_namespace: bool = False) -> tuple[list, str | None]:
    """Read only, with bounded backoff; a 403 cools down and never re-authenticates."""
    command = ["gh", "api", "--paginate", "--slurp", path]
    error = "not attempted"
    for delay in (0, 10, 30, 60, 120, 60):
        if delay:
            time.sleep(delay)
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode == 0:
            pages = json.loads(result.stdout)
            if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
                raise ValueError(f"cannot enumerate {path}: the answer is not a paginated listing")
            return [item for page in pages for item in page], None
        error = result.stderr.strip()
        if allow_empty_namespace and "http 404" in error.lower():
            return [], EMPTY_NAMESPACE
        if not any(s in error.lower() for s in (
            "error connecting", "could not resolve host", "connection reset",
            "timeout", "http 403", "http 429", "status code: 499",
        )):
            break
    raise ValueError(f"cannot enumerate {path}: {error.splitlines()[0] if error else 'unknown error'}")


def collect(repository: str = REPOSITORY) -> dict[str, Any]:
    metadata = json.loads(subprocess.run(
        ["gh", "api", f"repos/{repository}"], capture_output=True, text=True, check=True).stdout)
    branch = metadata["default_branch"]
    tip = json.loads(subprocess.run(
        ["gh", "api", f"repos/{repository}/branches/{branch}"], capture_output=True, text=True,
        check=True).stdout)
    sources = []
    names: list[str] = []
    tag_commits: dict[str, str] = {}
    for endpoint in ENDPOINTS:
        rows, note = _api(f"repos/{repository}/{endpoint}?per_page=100",
                          allow_empty_namespace=endpoint == REF_NAMESPACE_ENDPOINT)
        source = {"api": f"https://api.github.com/repos/{repository}/{endpoint}",
                  "count": len(rows), "complete": True}
        if note:
            source["answer"] = note
        sources.append(source)
        for row in rows:
            value = row.get("name") or row.get("tag_name") or row.get("ref")
            if not value:
                raise ValueError(f"cannot enumerate {repository}/{endpoint}: a row names no tag or release")
            value = str(value).removeprefix("refs/tags/")
            if endpoint == "tags" and isinstance(row.get("commit"), dict):
                tag_commits[value] = str(row["commit"].get("sha", ""))
            # A release is a publication whatever tag it sits on, so it is never an anchor.
            # The producers create lightweight refs directly at the source
            # commit. The independent namespace observation must agree with
            # the tags listing; a moved ref or an unresolved annotated object
            # cannot inherit an earlier observation's anchor classification.
            reference = row.get("object") if endpoint == REF_NAMESPACE_ENDPOINT else None
            reference_differs = endpoint == REF_NAMESPACE_ENDPOINT and (
                not isinstance(reference, dict) or reference.get("type") != "commit"
                or reference.get("sha") != tag_commits.get(value))
            if endpoint == "releases" or reference_differs or not anchor_matches(value, tag_commits.get(value)):
                names.append(value)
    anchors = sorted({name for name in tag_commits if anchor_matches(name, tag_commits[name])}
                     - set(names))
    return {
        "schema": SCHEMA,
        "issue": ISSUE,
        "repository": repository,
        "observedAt": datetime.now(timezone.utc).strftime(TIMESTAMP),
        "observedDefaultBranch": branch,
        "observedDefaultBranchSha": tip["commit"]["sha"],
        "sources": sources,
        "publishedRefs": sorted(set(names)),
        "dispatchAnchors": [{"ref": name, "commit": tag_commits[name]} for name in anchors],
    }


def anchor_matches(ref: str, commit: str | None) -> bool:
    """Whether `ref` is a release-program dispatch anchor naming exactly `commit`."""
    match = DISPATCH_ANCHOR.fullmatch(ref)
    if not match or not SHA.fullmatch(str(commit or "")):
        return False
    return str(commit).startswith(match.group(1) or match.group(2))


def expected_endpoints(repository: str) -> dict[str, str]:
    return {f"https://api.github.com/repos/{repository}/{endpoint}": endpoint
            for endpoint in ENDPOINTS}


def observation_time(receipt: dict[str, Any]) -> datetime:
    try:
        observed = datetime.strptime(str(receipt.get("observedAt", "")), TIMESTAMP)
    except ValueError as exc:
        raise ValueError("receipt must record a UTC observation timestamp") from exc
    return observed.replace(tzinfo=timezone.utc)


def verify(receipt: Any, repository: str = REPOSITORY) -> str:
    """Return the publisher identity this receipt proves had no publication when it was observed.

    Every field is load-bearing, so every field is checked exactly. The endpoint URLs must be
    the three real GitHub collection endpoints (this verifier does not fetch them, so a
    plausible-looking URL on another host would otherwise pass), and each count must be a genuine
    nonnegative integer (a string or null count would otherwise be summed as zero). A receipt says
    nothing about the time after its observation; only `confirm_current` does.
    """
    if not isinstance(receipt, dict) or receipt.get("schema") != SCHEMA:
        raise ValueError(f"expected a {SCHEMA} receipt")
    if receipt.get("repository") != repository:
        raise ValueError(f"receipt describes {receipt.get('repository')!r}, not {repository}")
    if not SHA.fullmatch(str(receipt.get("observedDefaultBranchSha", ""))):
        raise ValueError("receipt must pin the observed default-branch revision")
    observation_time(receipt)
    sources = receipt.get("sources")
    if not isinstance(sources, list):
        raise ValueError("receipt must enumerate its sources")
    expected = expected_endpoints(repository)
    observed_counts: dict[str, int] = {}
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("each source must be a mapping")
        api = source.get("api")
        if api not in expected:
            raise ValueError(f"{api!r} is not one of this publisher's GitHub publication "
                             "endpoints; only the exact api.github.com collections are evidence")
        endpoint = expected[api]
        if endpoint in observed_counts:
            raise ValueError(f"{endpoint} is enumerated more than once")
        if source.get("complete") is not True:
            raise ValueError(f"incomplete enumeration of {api}; pagination must finish")
        answer = source.get("answer")
        if answer is not None and (answer != EMPTY_NAMESPACE or endpoint != REF_NAMESPACE_ENDPOINT):
            raise ValueError(f"{endpoint} was not read as a complete listing: {answer}")
        count = source.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"{endpoint} count must be a nonnegative integer, not {count!r}")
        observed_counts[endpoint] = count
    missing = [endpoint for endpoint in ENDPOINTS if endpoint not in observed_counts]
    if missing:
        raise ValueError("publication namespaces not enumerated: " + ", ".join(missing))
    refs = receipt.get("publishedRefs")
    if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
        raise ValueError("receipt must list the refs it found")
    anchors = receipt.get("dispatchAnchors", [])
    if not isinstance(anchors, list):
        raise ValueError("dispatchAnchors must be a list")
    anchor_refs: set[str] = set()
    for anchor in anchors:
        if (not isinstance(anchor, dict) or set(anchor) != {"ref", "commit"}
                or not anchor_matches(str(anchor.get("ref", "")), anchor.get("commit"))):
            raise ValueError(f"{anchor!r} is not a nightly-candidate dispatch anchor naming the "
                             "commit it resolves to; an unclassified tag is a prior publication")
        if anchor["ref"] in anchor_refs:
            raise ValueError(f"dispatch anchor {anchor['ref']} is listed more than once")
        anchor_refs.add(anchor["ref"])
    found = len(refs) + observed_counts["releases"]
    if found or anchor_refs & set(refs):
        raise ValueError(f"{repository} has {found} prior publication ref(s); the "
                         "first-release model does not apply and each capability needs its own "
                         "introduction evidence")
    # Both tag namespaces must be fully accounted for by the anchors; a count the classified refs
    # do not explain is a tag nobody classified.
    for endpoint in ("tags", REF_NAMESPACE_ENDPOINT):
        extra = observed_counts[endpoint] - len(anchor_refs)
        if extra > 0:
            raise ValueError(f"{repository} has {extra} prior publication ref(s) in {endpoint} that "
                             "are not dispatch anchors; an unclassified ref withdraws the "
                             "first-release model")
        if extra < 0:
            raise ValueError(f"{endpoint} lists {observed_counts[endpoint]} ref(s) but the receipt "
                             f"claims {len(anchor_refs)} dispatch anchor(s); the unclassified ref "
                             "accounting is inconsistent")
    return repository


def confirm_current(receipt: Any, repository: str = REPOSITORY, *,
                    now: datetime | None = None, collector: Any = None) -> dict[str, Any]:
    """Prove nothing has been published up to now, by reading the publisher live.

    The pinned receipt is an immutable historical record that published SDK baselines cite by
    digest, so its age is not a defect and cannot be cured by replacing it. Its age proves nothing
    either: a server published a day after the observation is invisible to it. So the live reading
    must itself verify, must have been taken now, and must not predate the pinned one.
    """
    verify(receipt, repository)
    fresh = (collector or collect)(repository)
    verify(fresh, repository)
    observed = observation_time(fresh)
    if observed < observation_time(receipt):
        raise ValueError(f"live enumeration of {repository} at {fresh['observedAt']} predates the "
                         f"pinned receipt at {receipt.get('observedAt')}; the observation clock is "
                         "unreliable and the first-release premise is not established")
    age = (now or datetime.now(timezone.utc)) - observed
    if not -CLOCK_SKEW <= age <= LIVE_READING_WINDOW:
        raise ValueError(f"the enumeration of {repository} at {fresh['observedAt']} is not a current "
                         "reading; only a live enumeration at gate time establishes the first-release premise")
    return fresh


def digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    capture = subs.add_parser("collect", help="enumerate the publisher's live tag/release namespaces")
    capture.add_argument("--output", type=Path, default=RECEIPT)
    check = subs.add_parser("verify", help="accept a receipt only if it proves no prior publication")
    check.add_argument("receipt", type=Path, nargs="?", default=RECEIPT)
    check.add_argument("--confirm-current", action="store_true",
                       help="re-enumerate the publisher live and require it to still be empty")
    args = parser.parse_args(argv)
    try:
        if args.command == "collect":
            args.output.write_text(json.dumps(collect(), indent=2) + "\n",
                                   encoding="utf-8", newline="\n")
            print(f"WROTE: {args.output} {digest(args.output)}")
            return 0
        pinned = json.loads(args.receipt.read_text(encoding="utf-8"))
        if args.confirm_current:
            fresh = confirm_current(pinned)
            print(f"PASS: {REPOSITORY} still has no prior publication as of "
                  f"{fresh['observedAt']}; {digest(args.receipt)}")
            return 0
        verify(pinned)
        print(f"PASS: {REPOSITORY} had no prior publication as of {pinned['observedAt']}; "
              f"{digest(args.receipt)}")
        return 0
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError,
            subprocess.CalledProcessError) as exc:
        print(f"BLOCKED: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
