# Withdrawing a published 2026.1 release

This is the withdrawal procedure that exists in the release workflows today. It does not add a
workflow, a manifest status, or a tag. `promote.yml` is the publication path. Nothing in
`.github/workflows/` unpublishes a release.

## What publication does

`promote.yml` signs the publication tag with gitsign under that workflow's OIDC identity, pushes
`refs/tags/<tag>`, and verifies the published tag against the certified commit
(`tools/tag_signing.py` `sign` and `verify-remote`). If `git ls-remote` already sees the tag, the
sign step verifies it instead of re-signing.

The job `Create the platform release for the verified signed tag` then runs `gh release view`.
When that release exists with the same platform lock and server digest, the job leaves it alone and
goes on to the container tags. When it exists with other content, the job prints `refusing to
overwrite or resume` and exits 1. Otherwise it runs `gh release create` with `--verify-tag` and the lock assets named in
the workflow: gate report, platform manifest, compatibility matrix, platform lock, compatibility
ledger, SDK compatibility note, platform-release document, signed-tag receipt, finalized manifest,
and CycloneDX BOM, each with its signature bundle where the workflow signs one.

The last step of `promote.yml` starts `promote-server-tags.yml` in honua-server on the `ga` channel
with the certified server digest. For a release `<version>` that run points these tags of
`ghcr.io/honua-io/honua-server` at the released build:

| Tag | Kind |
| --- | --- |
| `:<version>` and `:<version>-aot` | version tags of this release |
| `:<year>.<n>`, when `<version>` is a patch such as `2026.1.1` | floating tag of the release line |
| `:latest` and `:latest-aot` | floating tags of the newest release |

A deployment that names a floating tag takes the released build at its next pull. The dispatch passes
no JIT digest, so `:latest-jit` does not move. `promote.yml` does not run `npm dist-tag` and does not
move a `:stable` tag or a Helm channel.

`schemas/customer-install-manifest.v1.schema.json` allows `status` values `pre-cut-rehearsal` and
`release-candidate` only. There is no `withdrawn` status. Do not invent one in the published
manifest.

## What an operator can do

1. Do not dispatch `promote.yml` for a tag whose GitHub release already exists. For
   the withdrawn release it would move the container tags to the withdrawn build again. Do not dispatch `rc-release`, `e2e-cloud-aws`, or `rc-channel-tag`
   from this procedure.
2. Do not delete the git tag or the GitHub release from this document. No workflow here does
   that, and deleting a tag is not a customer withdrawal.
3. Point the floating container tags back to the previous build. Do this before the notice goes out.
   Take the previous release's version and its `components.honua-server.digest` from the finalized
   manifest attached to that GitHub release, then rehearse the move and read the planned tags in the
   run summary:

   ```bash
   gh workflow run promote-server-tags.yml --repo honua-io/honua-server --ref trunk \
     -f server_aot_digest=<previous digest> -f release_version=<previous version> \
     -f channel=ga -f dry_run=true
   ```

   Dispatch it again with `dry_run=false`. The run needs the `release-promote` environment, verifies
   the build provenance of the previous digest and fails if a tag does not resolve to it. Then confirm
   that the tags no longer resolve to the withdrawn digest:

   ```bash
   for tag in latest latest-aot; do
     docker buildx imagetools inspect "ghcr.io/honua-io/honua-server:$tag" \
       --format '{{json .Manifest}}' | jq -r .digest
   done
   ```

   The version tags of the withdrawn release stay on the withdrawn build, so the notice names them.
   The floating tag of the release line moves back only when the previous release is in the same line.
   When the withdrawn release is the first one published, there is no previous build to point to: the
   floating tags stay on the withdrawn build, and the notice must say so.
4. Leave `customer-install-manifest.json` on its current status. A withdrawn record cannot be
   stored until the schema allows it.
5. Notify enrolled customers with the support policy published as revision **2026.1-r2**
   (`honua-site` `docs/policies/2026.1-support-policy.md`, section 3). Email **mike@honua.io**
   with subject `Honua support: <severity> <short impact>`. If that delivery fails, email
   **info@honua.io** with the original receipt time. The honua-support application is Preview
   and is not the required path.
6. Compose customers roll back with [UPGRADE-RUNBOOK.md](UPGRADE-RUNBOOK.md) section 6. AWS ECS
   customers use section 7. Lambda rollback in that section is Preview, not a GA topology.

## Advisory text

Send this as the manual email. It is not posted by a workflow. The tag paragraph is true only after
step 3 has moved the floating tags. If there was no previous build, replace its second sentence with
"They still point at the withdrawn build. Do not pull them."

```text
Subject: Honua support: critical withdrawal of <tag>

Honua is withdrawing published tag <tag> from customer use. Do not deploy it.
Keep the digest you recorded at install and follow the rollback runbook for
that topology. Docker Compose rollback is UPGRADE-RUNBOOK section 6. AWS ECS
rollback is section 7. Lambda rollback is Preview.

Publishing <tag> moved the container tags :latest and :latest-aot of
ghcr.io/honua-io/honua-server to the withdrawn build. They now point back at
<previous version>, digest <previous digest>. If you pulled either tag between
<publication time> and <time the tags were moved back>, you may be running the
withdrawn build: compare your digest with <withdrawn digest>.
The version tags :<version> and :<version>-aot still point at the withdrawn
build. Do not pull them. No npm dist-tag and no Helm channel was moved.

Contact: mike@honua.io
```

## What this document does not claim

- No withdrawal was rehearsed against a test lock. The overwrite refusal runs only when
  `promote.yml` is dispatched, and that dispatch belongs to the release session.
- Pricing and licensing while `Licensing__Mode=Disabled` stay as written in
  `release-notes/2026.1.md`. This file does not close the pricing ruling.
- The support-policy approval receipt and the honua-support rehearsal are not attached here.
- The AWS promise quickstart (install on ECS or Lambda, then publish a layer and a 2D map)
  was not run for this file. The Compose playbooks on honua-site are the customer quickstart
  this lane executed locally. See that pull request for the host port and the image tag.
