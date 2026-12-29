#!/usr/bin/env bash
# Download the manifest of the release a customer would upgrade from; without a promoted one there is no upgrade to drill.
set -euo pipefail

out="${1:?usage: fetch_prior_manifest.sh <directory>}"
release="$(python3 tools/check_upgrade.py --resolve-prior-release "$GITHUB_REPOSITORY")"
if [[ -z "$release" ]]; then
  echo "::error::No earlier promoted release exists, so there is no upgrade to verify"
  exit 1
fi
gh release download "$release" --repo "$GITHUB_REPOSITORY" --pattern finalized-manifest.yaml --dir "$out"
