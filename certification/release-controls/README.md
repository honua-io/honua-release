# Release-line control rollout — #236

This is a **blocked rollout proposal**, not evidence that #236 is complete. The
2026-09-06 Windows recheck after PR #287 merged finds CODEOWNERS in honua-release,
none in the other 16 repositories, and only one human collaborator
(`mikemcdougall`) in every one of the 17 repositories. GitHub does not permit an
author to approve their own PR. Another human must have write access **and** appear
in CODEOWNERS; adding a reviewer who is not an owner does not satisfy the rule.
The accompanying CODEOWNERS change establishes ownership in honua-release; it
cannot manufacture an independent approving human.

The current-versus-required inventory was posted before any settings changes:
https://github.com/honua-io/honua-release/issues/236#issuecomment-5557114421
No live settings have been changed. #236 remains must-fix-before-cut.

## Windows verification after merge

The fresh [`snapshot-2026-09-06-windows.json`](https://github.com/honua-io/honua-release/blob/8d698b336392312f424f35c3c4e3c164cb9cbbf7/certification/release-controls/snapshot-2026-09-06-windows.json) records each repository's exact
default-branch SHA, observed controls, and observation time. Its companion
[`audit-2026-09-06-windows.json`](https://github.com/honua-io/honua-release/blob/8d698b336392312f424f35c3c4e3c164cb9cbbf7/certification/release-controls/audit-2026-09-06-windows.json) remains **fail for all 17 repositories**. The release
promise still unmet is the adopted quality contract sections 4.4, 10.1 and 14:
reviewed release lines with required checks, no unreviewed bypass, and signed
native publication tags where applicable. Merging the proposal did not activate
these controls or provide an independent reviewer.

The three missing check denominators remain IaC, demo-infra and evidence.
The existing contexts in the other repositories still need the
implementation qualification described below. No collaborator was added and no
repository setting was changed. The lane requested an authorized additional
human owner; it cannot invent one or approve Mike-authored work as Mike.

Evidence files use UTF-8/LF on Windows and in Git. Capture and audit explicitly
write LF, and `.gitattributes` preserves the policy/snapshot bytes across
checkouts so their SHA-256 bindings remain reproducible. The native Windows
focused suite covers both capture and failure-receipt serialization, alongside
the independently specified control fixtures. An observed failure is not a
released pre-cut criterion; only the actual-candidate signature receipt must
wait for its tag.

Native validation: **44 focused tests pass**; the failure receipt's policy and
snapshot hashes also match the Git blobs at the linked historical revision. The broader Windows trial
reports **825 passed, 10 failed**: four Bash-dependent workflow assertions,
four copied pytest-cache access failures, and two default Windows text-encoding
failures. The broad run exposed subprocess Bash invocations in existing tests;
it is not rerun locally under the Windows-only host rule. This is not a green
full-suite claim. Required hosted `validate` must pass at the PR head; no test is
weakened, skipped or deleted to change these results.

## Concrete proposal

`policy.json` enumerates all 17 repositories from the adopted issue inventory,
including all nine manifest components. The renderer preserves the currently
required exact contexts as a baseline, binds them to the GitHub Actions app
(15368), and adds strict release-line checks, resolved threads, deletion and
force-push prevention, and **no bypass actors**. Approving-review count follows
the committed `review_model` in the next section. It targets `refs/heads/release/*`; it neither creates a
maintenance branch nor changes default-branch policy. In particular, server
trunk's adopted `strict=false` exception remains intact. SDK native `release/x.y`
and platform `release/2026.1` branches both match this pattern. Existing scratch
branches under `release/` also match and must be considered during rollout.
Site/demo/evidence may remain trunk-based and bind immutable snapshots to the
platform lock; future maintenance refs still receive the proposed protection.

## 2026.1 operator-approval model

Owner ruling 2026-09-29 (issue comment 5883910519): one human writer cannot approve
their own pull request. The committed `review_model` therefore renders
`required_approving_review_count` 0, `require_code_owner_review` false, and
`require_last_push_approval` false. The operator approves by merging after the
required checks pass. CODEOWNERS still names that operator. Two-person review is
deferred to 2026.2. Do not install a payload that requires one approving review:
it would block every owner-authored pull request. The default renderer, with no
`review_model`, still emits the two-person contract for tests of that contract.

`honua-demo-infra` now has a nonempty denominator: the two Manifest Drift contexts,
which run on every pull request. The other two empty denominators stay
unrenderable. This repository change does not call the rules API and does not
install a ruleset. Organization rules still need admin:org and must not be used,
because required checks differ by repository.

The 2026-09-06 record lists IaC, demo-infra, and evidence as empty denominators.
Rendering a repository whose `required_checks` list is empty still raises; no empty-check
ruleset can be installed by copying the output. Existing required contexts are
**not** automatically evidence that their aggregate implementations fail closed.
That implementation audit and the two remaining aggregates remain open under #236.

Render the exact reviewable API payloads without changing GitHub:

```sh
python3 tools/release_controls.py render honua-release > /tmp/release-branch-rules.json
python3 tools/release_controls.py render honua-release --tags > /tmp/release-tag-rules.json
```

Once the human ownership prerequisite and check qualification are satisfied,
apply these as repository rulesets through GitHub's rules API. Read back the
result and compare it with the expected payload. Do not delete or weaken existing
rulesets: GitHub aggregates matching rulesets, and the additional no-bypass rule
must stand on its own. No admin:org scope is needed for repository rulesets.
The current token's organization rules endpoint returns HTTP 404 with an explicit
admin:org scope diagnostic, but its repository permissions include admin.

## Evidence and repeatable validation

```sh
mkdir -p artifacts/release-controls
python3 tools/release_controls.py capture --output artifacts/release-controls/snapshot.json
python3 tools/release_controls.py audit artifacts/release-controls/snapshot.json --output artifacts/release-controls/audit.json
python3 -m pytest tools/test_release_controls.py -q
```

Capture uses only GET requests, paginates the ruleset/collaborator denominator,
and reads ownership at the inspected source SHA. Transient failures and 403s cool
down and retry the same command (10/30/60/120/60 seconds); it never authenticates.
Audit requires the complete repository denominator, records missing/unreadable
controls as failures, and writes SHA-256 bindings to the policy and snapshot.
A hash binds the bytes it names; it is not a signature or proof of freshness.
The September snapshot linked above is a point-in-time audit, not ongoing enforcement.

The historical [`audit-2026-09-06.json`](https://github.com/honua-io/honua-release/blob/8d698b336392312f424f35c3c4e3c164cb9cbbf7/certification/release-controls/audit-2026-09-06.json) is deliberately **fail**. Reproducing that
failure is expected; do not wire this historical receipt into `validate` as if it
were a current live gate. The PR's existing `validate` job runs the regression
suite, which independently specifies the required API values and mutates each
security control to prove rejection. It also rejects combining a bypassable
checks rule with a separate review rule into a fictitious complete protection.

## Signed publication tags — producer and trust policy

`tag_signing.py publication-tag` maps a promotable candidate label onto the GA tag in
the protected `refs/tags/honua-2026.1.*` namespace. A calendar candidate `2026.1-rc.N`
publishes `honua-2026.1.0` (the release title stays `Honua 2026.1`). An explicit patch
candidate `2026.1.Z-rc.N` publishes `honua-2026.1.Z`; appending another `.0` would name
`honua-2026.1.Z.0`, which is not the contract tag. Promotion asks the preserved producer
for that name, signs that tag at the certified commit and pushes it (see below), then
verifies the published remote tag before it creates the Release.

`certification/release-controls/tag-signing-policy.json` is the trust policy, and
`tools/tag_signing.py` is the producer and verifier. Together they close the "implement a
signing producer with an explicit trust policy" item below; the item's remaining half, an
authorized signing key, is an operator input this repository must not invent.

Three things are routinely mistaken for a signed tag, and all three are refused:

- GitHub's ruleset `required_signatures` rule verifies **commit** signatures, not tag objects.
- The renderer's tag rules (`update`, `deletion`) give **immutability**. Immutability is not a
  signature.
- `gh release create` without `--verify-tag` writes a **lightweight** tag:
  a ref straight at a commit, with no tag object, so there is nothing that could be signed. The
  promotion now requires the already published signed tag and passes `--verify-tag`.

A qualified publication tag is an annotated tag object whose signature verifies against a signer
the trust policy names.

**Keyless (founder decision D11, 2026-10-26).** honua-release's signer is
`honua-release-promote`: format `gitsign`, issuer `https://token.actions.githubusercontent.com`,
identity `https://github.com/honua-io/honua-release/.github/workflows/promote.yml@refs/heads/trunk`.
After release-promotion approval and the all-green finalize, `promote.yml` installs the pinned,
checksum-verified gitsign (`tools/install_gitsign.sh`). It runs `tag_signing.py sign`, which
writes `git tag -s` through gitsign, so Fulcio certifies the workflow's own OIDC identity and
Rekor logs the signature. Then it pushes the tag. `verify-remote` fetches only the published
ref into a fresh repository and runs `gitsign verify-tag` with that exact identity and issuer.
It refuses an unsigned or lightweight tag, a tampered tag, a signature by any other identity or
issuer, and a tag that does not point at the certified commit. There is no key to nominate,
store or rotate, and the policy refuses a loose keyless signer: another issuer, an identity
pattern, or a fingerprint. Customer verification commands are in `docs/VERIFYING-RELEASE-TAGS.md`.

**Nightly lock tags.** The mint job in `nightly-certification.yml` signs each
`refs/tags/nightly-lock/<label>` the same way, as its own identity
(`.../nightly-certification.yml@refs/heads/trunk`). It uses `tag_signing.py sign-keyless`,
which takes the running workflow's identity and the `refs/tags/nightly-lock/*` namespace,
because lock tags are not publication tags and are not in this policy. It verifies that exact
identity before `git push` without force. The `nightly-lock tags immutable` ruleset (update
and deletion blocked, creation allowed, no bypass) therefore admits the one creating push and
refuses any rerun that tries to re-sign or move a published lock. `mint_nightly_lock.py
sync_history` reads both signed (annotated) and legacy lightweight lock tags.

**Keyed (ssh/openpgp).** The policy holds **fingerprints only**. Public key material stays in
an operator-supplied allowed-signers file that is never committed, and any principal in that
file whose fingerprint the policy does not name is rejected. Widening the operator's trust
material cannot widen the policy.

```sh
python3 tools/tag_signing.py check-policy
python3 tools/tag_signing.py sign honua-release honua-2026.1.0-rc.1 \
  --target <40-hex commit> --message "2026.1.0-rc.1" --git-dir . \
  --allowed-signers /path/to/allowed_signers --output signed-tag-receipt.json
python3 tools/tag_signing.py verify honua-release honua-2026.1.0-rc.1 \
  --git-dir . --allowed-signers /path/to/allowed_signers
```

`sign` refuses a tag outside the repository's protected namespace, a mutable target, an existing
tag (publication tags are never moved), and a configured key the policy does not authorize; it
then verifies what it actually wrote.

A receipt file is an unauthenticated claim about a verification someone says happened, so it
qualifies nothing on its own. `audit --signing-receipts <file>` takes
`{repository: {receipt, gitDir, allowedSigners}}` and `--release-identity <file>` takes
`{repository: {tag, target}}`; the signed-tag failure is dropped only when **all** of the
following hold, and none of them is sufficient alone:

- the receipt is bound to the committed trust policy's exact bytes and an authorized fingerprint;
- its tag and peeled target equal the audited release identity — a namespace pattern such as
  `refs/tags/v*` is not a release identity, so a receipt for an old or throwaway signed tag
  cannot clear the control for the tag the candidate actually publishes;
- the tag object re-verifies cryptographically in the named repository *now*, and the fresh
  verification's tag object, target, target type and signature all equal the receipt's.

`audit` also runs the namespace parity check itself, so a drifted signing policy that authorized
tags outside `policy.json`'s immutable namespaces is reported as a per-repository failure rather
than depending on an operator running `check-policy`. `audit` is itself an operator command that
no workflow runs, so the same parity check also runs unconditionally in the branch-protected
`validate` job (`.github/workflows/manifest-validate.yml`): a drifted trust policy cannot land.

The committed policy nominates keyless `gitsign` signers for `honua-release`
(`honua-release-promote`, the promote workflow identity) and `honua-mobile`
(`honua-mobile-dotnet`, the experimental mobile NuGet tag signer).
The other four repositories with native publication tags (`geospatial-grpc`, `honua-helm`,
`honua-sdk-dotnet`, `honua-sdk-python`) still nominate none, so every command for them fails
closed. The audit's signed-tag control for honua-release still needs the actual-candidate
receipt, which can exist only after promotion has signed that candidate's tag. The trust policy's tag
namespaces are checked against `policy.json`, so the two cannot drift apart.

Keyless regression evidence lives in `tools/test_tag_signing_gitsign.py`. It uses one real,
Rekor-logged gitsign signature made by another GitHub Actions workflow
(`tools/fixtures/gitsign/`). That signature verifies against its true identity and is refused
for the promote identity, both directly and through the executed promote guard step.
Unsigned, lightweight and tampered tags are refused as well. Keyed regression evidence lives
in `tools/test_tag_signing.py`. It does not mock signatures: each test
builds a throwaway repository, generates an ephemeral SSH key inside the test's temporary
directory, and makes git produce a real signed tag object. Fingerprints are computed
independently with `ssh-keygen -lf`, and the tamper test rewrites signed tag bytes and rehashes
the object so a genuinely broken signature is what fails. Adding `--signing-receipts` did not
change any committed audit: [`audit-2026-09-06.json`](https://github.com/honua-io/honua-release/blob/8d698b336392312f424f35c3c4e3c164cb9cbbf7/certification/release-controls/audit-2026-09-06.json) and [`audit-2026-09-06-windows.json`](https://github.com/honua-io/honua-release/blob/8d698b336392312f424f35c3c4e3c164cb9cbbf7/certification/release-controls/audit-2026-09-06-windows.json) both
still reproduce byte-for-byte from their snapshots.

## Unmet acceptance criteria and sequencing

`python3 tools/release_controls.py operator-actions` prints the click-ops below and
performs none of them. It exits nonzero while a policy prerequisite is still open.
Do not wire that command into `validate`; it describes work this repository cannot do.

- Nominate and authorize an independent human code owner, add that identity to
  the policy and CODEOWNERS, and land ownership PRs in the remaining repositories.
  No user/team is invented and no collaborator access is granted by this PR.
- Qualify each aggregate implementation and implement the four missing required
  check denominators before activating their rulesets.
- Apply/read back all release-line controls and prove a denied unreviewed change
  plus an independently reviewed allowed change. Those are pre-cut requirements;
  the absence of a candidate does not release them.
- `tag-signing-policy.json` actively nominates keyless `gitsign` workflow identities for
  `honua-release` (`honua-release-promote`) and `honua-mobile` (`honua-mobile-dotnet`). The
  remaining four native tag-publishing repositories (`geospatial-grpc`, `honua-helm`,
  `honua-sdk-dotnet`, `honua-sdk-python`) still need nominated keyless workflow identities, so
  `audit_repository` continues to report them as unqualified. It accepts a `tag_signing` receipt
  bound to the committed policy bytes, never a snapshot boolean.
- Qualify the native tag namespace in repositories without declared tag rules, and
  enforce tag immutability. The renderer's tag rules prevent update/deletion; they
  do **not** require annotated-tag signatures.
- For `honua-release`, `promote.yml` already signs the annotated publication tag keyless with
  `gitsign` (using `honua-release-promote`), pushes it, and verifies the published remote tag
  without creating a lightweight substitute. Wire keyless signing into publication for the
  remaining four native tag-publishing repositories after each nominates a signer in
  `tag-signing-policy.json`.
- The signature receipt for the actual candidate/native release tags must wait
  until those tags exist. That receipt alone is candidate-dependent. The signing
  producer, trust policy, and branch controls remain pre-cut implementation work.

GitHub semantics: [ruleset API](https://docs.github.com/en/rest/repos/rules),
[available rules](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets),
[CODEOWNERS](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners).

## Promotion consumes only a verified remote tag

`promote.yml` preserves the current protected-default-branch verifier and both control
policies before checking out the older certified candidate. An old candidate therefore
cannot restore a revoked signer or weaken current namespace policy. After finalization,
`tag_signing.py verify-remote` fetches only the requested tag into an isolated bare repository,
verifies its signature, requires its embedded name to match the publication ref, and checks
that it directly targets the exact certified source commit. A local checkout tag cannot
substitute for the published ref. Missing tags, lightweight tags, tampered signatures,
aliased signed tags, and signatures on other candidate commits all stop promotion.

For `honua-release`, `promote.yml` uses the active keyless `gitsign` signing policy in
`tag-signing-policy.json`: it signs the annotated publication tag via GitHub Actions OIDC, pushes
it, and verifies the published tag with `gitsign verify-tag` against the nominated
`honua-release-promote` identity and issuer. No static private key or SSH trust secret is required
for `honua-release` promotion. The other four native tag-publishing repositories remain blocked
until their signing workflows are nominated in `tag-signing-policy.json` and native tag
immutability is enforced. SSH and OpenPGP remain optional formats supported by
`tools/tag_signing.py` if a repository later adopts keyed signing with separately provisioned
public trust material.

The verification receipt is keyless-signed alongside the release blobs and attached to the
GitHub Release. `gh release create --verify-tag` refuses to manufacture an absent tag. Live
tag immutability remains a required control: verification and release creation are separate
operations, so a mutable remote tag must not be treated as safe between those operations.
No release was published and no GitHub settings were changed by this implementation.

Tests execute the actual workflow verification command against a temporary bare remote
with a real SSH-signed tag. Expected commit and tag object IDs come directly from fixture Git
commands, and the expected key fingerprint comes from `ssh-keygen -lf`. The negative fixtures
also prove that a signed local-only tag cannot pass and that changing the certified commit
refuses promotion. This is machinery evidence, not an actual-candidate signature receipt.
