#!/usr/bin/env python3
"""Name what a drill installs, from the release manifests, as lines for a workflow's environment."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from cfn_drill_proof import DIGEST_RE, SHA_RE, arm64_digest, installer_commit, require, server_component


def image_of(manifest: Path) -> str:
    """The release's linux/arm64 server image, pinned by the digest that its running tasks report."""
    server = server_component(manifest)
    digest = arm64_digest(server)
    require(DIGEST_RE.fullmatch(digest), f"{manifest} names no linux/arm64 server digest")
    return f"{str(server['image']).split('@')[0].rsplit(':', 1)[0]}@{digest}"


def installer_of(manifest: Path) -> str:
    """The installer commit whose template the release ships."""
    commit = installer_commit(manifest)
    require(SHA_RE.fullmatch(commit), f"{manifest} names no installer commit")
    return commit


def plan(candidate: Path, prior: Path | None) -> dict[str, str]:
    """A restore drill installs the candidate; an upgrade drill installs the earlier release first."""
    image = image_of(candidate)
    if prior is None:
        return {"HONUA_DRILL_IMAGE": image}
    earlier = image_of(prior)
    require(earlier != image, "the earlier release runs the candidate's image")
    return {"HONUA_DRILL_IMAGE": earlier, "HONUA_DRILL_CANDIDATE_IMAGE": image,
            "HONUA_DRILL_PRIOR_INSTALLER": installer_of(prior), "HONUA_DRILL_CANDIDATE_INSTALLER": installer_of(candidate)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="The candidate's platform manifest")
    parser.add_argument("--prior-manifest", type=Path, help="The earlier release's platform manifest, for an upgrade")
    args = parser.parse_args(argv)
    try:
        planned = plan(args.manifest, args.prior_manifest)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"::error::no drill can be planned: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print("\n".join(f"{name}={value}" for name, value in planned.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
