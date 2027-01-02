# Release-cell Lambda version inventory

This root adopts only the existing `honua-release-cicd:release-cicd-guardrails`
inline policy. It makes three reviewed changes:

1. It exempts `lambda:ListVersionsByFunction` from the standing-resource deny.
2. It replaces the genuine-model canary's Bedrock allowlist (`BedrockInvokeOnlyCanaryModel`) with
   five models (20 ARNs total): Claude Sonnet 5.5 (`anthropic.claude-sonnet-5-5`), Claude Sonnet
   4.6 (`anthropic.claude-sonnet-4-6`), OpenAI GPT-6.1 Terra (`openai.gpt-6.1-terra`), Claude Opus
   5.5 (`anthropic.claude-opus-5-5`), and OpenAI GPT-6.1 Sol (`openai.gpt-6.1-sol`). Each model is
   allowed through its US cross-region inference profile and the three member-region foundation
   models (`us-east-1`, `us-east-2`, `us-west-2`). Sonnet 4.6 stays as the shipped default. Claude
   Sonnet 4.5 is retired (founder, 2026-10-28). The account itself must still be granted access to
   each model by AWS.

3. It lets the terminal model canary use its key-custody keys. `kms:Encrypt` and `kms:Decrypt` are
   allowed on the key-ring and saved-connection wrapping keys only when the `HonuaPurpose`
   encryption context equals the server's purpose for that key. `kms:Sign`, `kms:Verify` and
   `kms:GetPublicKey` are allowed on the transcript signing key. These five actions are exempt from
   the certification-region deny only for those three keys.

The executor reads the three key ARNs, resolved from the custody aliases, from
`HONUA_AWS_KMS_KEY_RING_KEY_ARN`, `HONUA_AWS_KMS_CONNECTION_KEY_ARN` and
`HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ARN`. It refuses values that are not full key ARNs in the
deployment account. It accepts the original snapshot or the revision that allows only the first
three canary models as the live starting point.

All other statements, resource conditions, regions, mutation restrictions and existing grants are
preserved. It adds no role,
role chaining, write permission or secret-value API. The existing release role's
grants must independently allow the inventory action.

The complete-cell retirement helper needs every regional function version to
check whether a foreign function consumes a cell's retained runtime settings.
The read must succeed before a delete-only retirement plan can proceed.
Version inventory includes environment configuration; the runner must keep it
private and must never publish the values as evidence.

The deployment entry point is the checked-in
`honua-iac/.github/workflows/release-cell-inventory-policy.yml` on protected trunk.
Pass the full reviewed release trunk commit and `mode=plan`. After reviewing its
metadata receipt, use `mode=deploy` through the existing source-defined
`terraform-live-approval` human-review environment. The executor imports the
fixed resource, reviews one in-place saved plan, rechecks live policy drift,
applies that exact plan, and verifies live readback. It refuses any other live
policy revision, creation, replacement, deletion or second resource.

The policy is already a standing resource with an immutable import identity;
each ephemeral runner imports that same identity. Terraform state and full
plans remain private to that job, and only identity, hashes and status leave it.
After an interrupted apply, a new run accepts any of the three reviewed policy revisions: the
exact original policy (`guardrails.before.json`), the exact intermediate three-model revision
(`applied_policy`, allowing only the first three canary models), or the exact desired policy (all
five canary models plus the KMS custody grants). Any other state requires source reconciliation.
There is no policy deletion or rollback-to-broad-access command.

A successful policy deployment is permission preparation only. The original
cell recovery workflows must still produce actual complete inventories, saved
delete-only plans, deletion observations and unresolved-cost reconciliation.
