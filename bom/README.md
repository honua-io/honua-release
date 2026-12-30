# bom/

SBOM + provenance aggregation. Each component emits a per-artifact SBOM (CycloneDX/SPDX); the release train
aggregates them into a **platform BOM** for the release label, plus SLSA-style provenance attestations and
signatures (keyless via OIDC). Shipped with the release so customers can scan exactly what they run.

**Wired:** `tools/platform_lock_bundle.py` (`build_bom`) builds the released platform BOM (**CycloneDX 1.5**,
canonical JSON with no `serialNumber` or `metadata.timestamp`) from the frozen `platform-lock.json` at freeze
time (and in `.github/workflows/gate-sbom.yml` strict mode) — one CycloneDX `container` or `library` component
per locked artifact with its version, `bom-ref`, SHA-256/SHA-512 `hashes`, `purl` (`npm`/`nuget`/`pypi`),
and properties including `honua:coordinate`, `honua:artifactSourceRevision`, `honua:componentSourceRevision`,
`honua:repository`, `honua:lifecycleStatus`, `honua:supportTier`, and contract/schema versions, bound to
`honua:platformLockDigest` in `metadata.properties`.
At promote (`.github/workflows/promote.yml`), `tools/platform_lock_bundle.py --check` verifies the frozen
`candidate/bom.cdx.json` against the attested `platform-lock.json`, copies it as `bom.cdx.json`,
**keyless-signs** it (cosign / Fulcio + Rekor) by the workflow's OIDC identity, and attaches it to the
`Honua YYYY.N` GitHub Release alongside its Sigstore `.bundle` (signature, Fulcio certificate, and Rekor
transparency-log material). Verify it with:

```bash
cosign verify-blob bom.cdx.json \
  --bundle bom.cdx.json.bundle \
  --certificate-identity 'https://github.com/honua-io/honua-release/.github/workflows/promote.yml@refs/heads/trunk' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Unit-tested in `tools/test_platform_lock_bundle.py`.

**Wired (gate f):** `.github/workflows/gate-sbom.yml` (reusable, run by the release train) generates a
**per-artifact SBOM of the pinned server image via Syft in BOTH CycloneDX and SPDX**, plus the aggregated
platform BOM (via `tools/platform_lock_bundle.py` in strict mode; `tools/generate_bom.py`, tested in
`tools/test_generate_bom.py`, runs only in bootstrap mode when enforcement is not strict), landing everything
in `bom/` as run artifacts. It self-skips (blocked, bootstrap) when the image can't be pulled, and can
genuinely fail (empty/failed SBOM, malformed manifest).

**Still a stub:** ingesting each SDK/chart/iac component's *own* per-artifact SBOM so the platform BOM
nests transitive deps (today only the server image is Syft-scanned per-artifact; the rest are covered by
the manifest-derived aggregate), and SLSA provenance attestations beyond the keyless blob signatures.
