#!/usr/bin/env bash
# Verify a platform lock's attestation and keep the result in a log.
# A train or manual freeze started from a ref other than trunk signs the lock with this run's own ref.
set -euo pipefail

lock="${1:?lock path required}"
log="${2:?log path required}"

for source_ref in refs/heads/trunk "$GITHUB_REF"; do
  if gh attestation verify "$lock" --repo "$GITHUB_REPOSITORY" --source-ref "$source_ref" > "$log"; then
    exit 0
  fi
done
echo "::error::$lock has no attestation from refs/heads/trunk or $GITHUB_REF" >&2
exit 1
