#!/usr/bin/env bash
# Prove LOCK_DIR/platform-lock.json is the candidate release-train froze, with digest LOCK_DIGEST.
set -euo pipefail
fail() { echo "::error::$1"; exit 1; }

[[ "${LOCK_DIGEST:-}" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "platform_lock_digest must be sha256:<64 hex>"
for input in platform-manifest.yaml compatibility-matrix.yaml platform-lock.json; do
  [ -f "$LOCK_DIR/$input" ] || fail "lock artifact is missing $input"
done
for input in platform-manifest.yaml compatibility-matrix.yaml; do
  gh attestation verify "$LOCK_DIR/$input" --repo "$SIGNER_REPOSITORY" \
    --signer-workflow "$SIGNER_REPOSITORY/.github/workflows/release-train.yml" \
    --source-ref refs/heads/trunk \
    || fail "$input is not attested by release-train on trunk"
done
label="$(python -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["platformRelease"])' "$LOCK_DIR/platform-manifest.yaml")"
rederived="$(mktemp -d)"
python tools/platform_lock_bundle.py "$LOCK_DIR/platform-lock.json" \
  --manifest "$LOCK_DIR/platform-manifest.yaml" --matrix "$LOCK_DIR/compatibility-matrix.yaml" \
  --label "$label" --out-dir "$rederived" --qualification \
  || fail "the qualification lock cannot be re-derived from its attested inputs"
cmp -s "$LOCK_DIR/platform-lock.json" "$rederived/platform-lock.json" \
  || fail "platform-lock.json differs from the lock re-derived from its attested inputs"
actual="sha256:$(sha256sum "$LOCK_DIR/platform-lock.json" | cut -d' ' -f1)"
[ "$actual" = "$LOCK_DIGEST" ] || fail "platform lock digest $actual is not the dispatched $LOCK_DIGEST"
echo "lock_path=$LOCK_DIR/platform-lock.json" >> "$GITHUB_OUTPUT"
echo "verified candidate lock $actual"
