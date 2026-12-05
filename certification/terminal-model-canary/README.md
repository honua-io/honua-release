# Terminal-model canary harness

This directory defines the harness-only evidence contract for honua-release#161. It does not claim
that a model has completed the 2026.1 journey. Live execution remains sequenced after the deterministic
#123 driver is green against the same candidate.

The harness imports stage numbers, IDs, commands, and milestones from
`../terminal-journey/journey.v1.json`. Every receipt records that file's path and SHA-256. The
integrated `certification/terminal-journey/live_driver.py` implements `driver-protocol.v1.json` and
observes the same candidate endpoint the model uses.

## Endpoint configuration

The client uses the candidate server's `POST <base-url>/v1/studio/ai/chat` signed SSE
proxy. For the #377 promise journey, configure a provider named `bedrock` with
adapter kind `bedrock`; the harness checks that capability, explicitly selects it,
and requires signed Claude-on-Bedrock provenance. It never calls a provider directly.

- `TERMINAL_MODEL_BASE_URL` — candidate API base URL (normally ending in `/api`),
  or the complete `/v1/studio/ai/chat` URL. Plain HTTP is restricted to loopback;
  redirects and direct provider URLs are refused before credentials are sent.
- `TERMINAL_MODEL_NAME` — exact Claude model identifier accepted by the candidate's
  Bedrock adapter: an AWS-controlled `anthropic.claude-*` foundation model ID or a
  system inference profile ID prefixed with `us.`, `eu.`, `apac.`, or `global.`
  (for example, `us.anthropic.claude-sonnet-4-6`). Operator-controlled aliases,
  custom/imported model ARNs, and application inference profiles cannot certify the
  model family and are rejected. Supply IDs rather than ARNs. See the
  [AWS model ID documentation](https://docs.aws.amazon.com/bedrock/latest/userguide/models-get-info.html).
- `TERMINAL_MODEL_API_KEY` — admin credential for the candidate endpoint. Select `bearer` for a
  bearer token or `x-api-key` for the bootstrap admin API key. The endpoint workflow requires the
  secret. Receipts record only its environment-variable reference.
- `TERMINAL_MODEL_TENANT` — tenant resolved by the candidate for that credential. Supply it for
  bearer authentication. The bootstrap admin API key defaults to `public` if the variable is omitted.
- `TERMINAL_MODEL_RUNTIME` and `TERMINAL_MODEL_QUANTIZATION` — explicit receipt metadata.
- `TERMINAL_MODEL_SIGNING_MANIFEST_SHA256` — required platform-controlled SHA-256 of the canonical
  candidate transcript-signing manifest. Candidate-published keys are accepted only when that
  manifest matches this independently configured trust anchor.

Missing endpoint configuration produces a `skipped` receipt and a visible notice. It can never produce
`pass`. A configured endpoint without the #123 adapter produces `blocked`, naming that dependency.
An attempted live run also requires a repository-local path to #123's green receipt plus explicit
runtime and quantization identifiers. The harness parses that receipt, requires a passing roster and
all imported stages, enforces a 24-hour freshness window, and exact-matches its release, server, and
#123 client-artifact pins to the candidate manifest. It records the validated receipt's path and hash;
an arbitrary, stale, blocked, incomplete, or differently pinned receipt fails before model execution.

The workflow `model` input stays free text. When it is empty, the run uses the repository
variable or the profile named in the workflow. Ids:

- Shipped default, until that workflow default changes: `us.anthropic.claude-sonnet-4-6`
- Latest models: `us.anthropic.claude-opus-5-5`, `us.anthropic.claude-sonnet-5-5`,
  `us.openai.gpt-6.1-sol`, `us.openai.gpt-6.1-terra`

The promise-journey provenance check accepts only `anthropic.claude` ids. Opus 5.5 and
Sonnet 5.5 match that check. GPT-6.1 Sol and Terra do not, until
`tools/terminal_model_canary.py` accepts them. Sonnet 4.5, Haiku 4.5, and GPT-5 are not
ids for this harness.

## Evidence boundary

Every action is attributed as either:

- `MODEL_SELECTED`: a command or tool call parsed from a captured model response; or
- `HARNESS_DRIVEN`: workspace setup, error injection, separate-principal approval, verification, or
  teardown.

Model actions must reference the redacted assistant transcript entry that selected them. The harness
injects one recoverable error through the driver, records the harness action that armed it, the model
action whose driver result reports that exact error ID, and the later model action whose driver result
reports recovery of that ID.

Intermediate diagnostic actions may succeed without proving recovery. They consume
the existing stage action budget; the stage cannot complete until a candidate
result proves recovery of the exact injected error. Unrelated success, a different
error ID, a false recovery claim or exhausted limits cannot pass this requirement.

Prompts, responses, requests, and results are recursively redacted; the receipt
stores only their SHA-256, UTF-8 byte count and `digest-only` marker.
The schema rejects raw payloads and extra fields. Redacted model context stays in
memory for subsequent turns and is never replayed from receipt digests. Each live run
uses a cryptographically random nonce, signed provider-event bytes bind both SSE names and data, and
the signed reported model must exactly match the requested model.

## Attempt identity, lock binding and failure attribution

Every receipt is one attempt of the `genuine-model` journey on one cell (fix unit J3 of the 2026.1
rc.3 plan). The schema requires:

- `mode` — always `genuine-model`.
- `cell` — `local-docker`, `aws-ecs/postgresql`, or `aws-serverless/postgresql` (`--cell`). The Redis cell identities remain readable for historical replay. EKS remains Preview.
- `attempt` — `1` or `2` (`--attempt`). Qualification reads attempt 1. Attempt 2 is recorded only after an infrastructure failure on attempt 1, and it does not qualify the cell.
- `lockDigest` — `sha256:<hex>` of the exact `platform-lock.json` under certification
  (`--lock-digest`). With `--lock <path>` the harness hashes those bytes and fails the receipt if they
  differ.
- `serverImage` — the honua-server `image@digest` the cell composes from `platform-manifest.yaml`
  (the same reference the deterministic #123 receipt must name). Operator ruling 2026-10-22: rc
  gates need a green trunk run against any build, so a run without a caller's lock binds this image
  instead. It binds a pass only once the green deterministic receipt verified that candidate. A live
  run bound to neither is refused (`blocked`), and a pass bound to neither is rejected by both the
  harness and the schema. An image-bound receipt counts for no lock in promotion readiness.
- `failureAttribution` — `null` exactly when the attempt passed; otherwise `model`,
  `infrastructure`, or `undetermined`. `model` means the model failed: no parseable or valid action,
  no stage progress within the bounded action budget, no recovery from the injected error, never
  reaching the approval boundary, or a failed oracle on state the model produced (a stage observation
  or the final verification). `infrastructure` requires evidence: a transport error, a provider 5xx,
  or a driver crash. `undetermined` is every other cause, including a 4xx, a config or lock mismatch,
  setup that is not ready, contradictory driver evidence, and malformed verification. Undetermined
  counts as a qualification failure. The first attribution wins, so a teardown error after a model
  failure stays a model failure.
- `completedAt` — when the attempt finished.

Plain HTTP is accepted for loopback, and for exactly one other host: the cloud cell's own
harness-provisioned load-balancer hostname, named with `--allow-http-cell <hostname>`. The cell's
application key is random per run and is destroyed with the cell. HTTPS on the cell is 2026.1.x
hardening. Any other non-loopback HTTP host is still refused, and the exemption never covers a
provider endpoint (only an `*.elb.amazonaws.com` host qualifies). The receipt records
`endpoint.transport` (`https`, `http-loopback` or `http-cell-allowed`) and `endpoint.transportHost`,
so promotion evidence states how the key travelled. `e2e/run_cloud.py --phase model-canary` passes
the provisioned cell's host.

The harness also refuses a run whose driver reports a different candidate endpoint (`baseUrl`) than
the model proxy: a driver that composed a local stack cannot certify a cloud cell, or the reverse.

`tools/model_journey_report.py` folds a cell's attempts into the journey row that
`tools/mint_nightly_lock.py --declare-evidence` retains as
`promotion-receipts/nightly-model-journey/receipt.json`. Each attempt keeps its own `lockDigest`, and
`tools/check_promotion_readiness.py` refuses any attempt bound to another lock.

## Workflow

`.github/workflows/terminal-model-canary.yml` schedules the local Docker cell at 08:45 UTC and
accepts manual `local-docker` and `endpoint` targets. The local job runs the deterministic journey
first and passes its receipt to the canary. The stack routes the candidate's `StudioAiProxy` to
Bedrock and signs through the retained ML-DSA-65 KMS key. Bedrock and KMS credentials reach the
container through the `HONUA_CANARY_AWS_*` variables. A run without a lock digest can record an
image-bound receipt after verifying the deterministic candidate. Promotion requires the exact lock.

The manual `endpoint` target is a diagnostic harness. The endpoint URL alone supplies no independent
image observation or external target configuration, and the local driver refuses a proxy at a
different origin than the candidate it starts. Use local Docker or the AWS PostgreSQL split-phase
run below for candidate qualification.

### Fresh AWS PostgreSQL qualification

The retired `e2e-cloud-aws.yml` matrix does not provision fresh AWS cells. In an operator-owned
split-phase run, pass `--target aws-ecs` or `--target aws-serverless` and `--topology postgresql`
throughout. Both roots accept `HONUA_ENABLE_BEDROCK_AI=true` for Bedrock. To qualify the model journey,
supply the retained ML-DSA-65 key's transcript key ID and exact KMS key ARN for provision, model
canary and teardown. Supply the protected manifest digest to the model canary. Set the two retained
symmetric key ARNs for provision and teardown, too.

The `model-canary` phase uses the same target config and endpoint as the deterministic full-workflow
journey. It requires the exact candidate image and target SHA-256, a successful GP job, and an output
digest in the deterministic receipt. ECS uses the generic Server image. Lambda uses the distinct
`awsLambdaImage` and `awsLambdaDigest` pins. The driver observes the external endpoint, mints bounded
application principals and revokes them after the attempt. The canary verifies each model action's
signed transcript with the expected tenant, provider, model, endpoint and request nonce, using the
v2 manifest's public key and its protected digest. Python verification requires `cryptography>=47.0.0`.

Archived Redis receipts remain readable under their original cell and profile names. A pinned
historical Ed25519 canary can replay with `--historical-ed25519`. The serving-refusal profile records
a typed refusal and `functionalGpExecuted: false`, so it cannot satisfy the PostgreSQL GP gate.

Unit and workflow tests establish the verifier and admission behavior. AWS qualification requires
live, exact-candidate PostgreSQL full-workflow and signed model receipts from the provisioned cells.

### Repository settings

| Kind | Name | Purpose |
|---|---|---|
| variable | `HONUA_AWS_ROLE_ARN` | OIDC role for the hosted local job. Grant it the required model inference and exact managed-key operations. |
| variable | `HONUA_AWS_KMS_KEY_RING_KEY_ARN` | Immutable ARN of the retained symmetric data-protection key ring key. |
| variable | `HONUA_AWS_KMS_CONNECTION_KEY_ARN` | Immutable ARN of the separate retained symmetric saved-connection key. |
| variable | `HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ID` | Transcript key ID advertised in the candidate's v2 signing manifest. |
| variable | `HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ARN` | Immutable ARN of the retained ML-DSA-65 KMS signing key. |
| variable | `TERMINAL_MODEL_SIGNING_MANIFEST_SHA256` | Independently trusted lowercase SHA-256 of the canonical v2 `transcriptSigning` object. Serialize that object as sorted, compact UTF-8 JSON. |
| variable | `TERMINAL_MODEL_TENANT` | Candidate tenant for the named endpoint workflow. Required with bearer authentication. |
| variable | `TERMINAL_MODEL_NAME` (optional) | Bedrock model ID. Defaults to `us.anthropic.claude-sonnet-4-6`. |
| secret | `TERMINAL_MODEL_API_KEY` | Admin credential for the named endpoint workflow. |
| secret | `RELEASE_GH_TOKEN` | Fetches pinned client sources for the journey. |
