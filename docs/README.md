# honua-release documentation index

Start here when cutting, qualifying, or auditing a Honua 2026.1 release.
The authoritative release admission contract is
[`certification/release-promise.v2.json`](../certification/release-promise.v2.json),
documented in [`certification/RELEASE-PROMISE.md`](../certification/RELEASE-PROMISE.md).

## Active 2026.1 release runbooks

| Document | Purpose |
| --- | --- |
| [`certification/RELEASE-PROMISE.md`](../certification/RELEASE-PROMISE.md) | Authoritative release-promise v2 contract, 15 required rows, receipts, `candidate-round.yml`, `exploratory-receipt.yml`, `produce-runs-itself-proof.yml`, and `rulings.v1.json` |
| [`RELEASE-CUT-CHECKLIST.md`](RELEASE-CUT-CHECKLIST.md) | End-to-end 2026.1 release cut, burn-in, S3 Object Lock, and promotion checklist |
| [`2026.1-operating-envelope.md`](2026.1-operating-envelope.md) | Supported 2026.1 operating envelope (AWS ECS Fargate ARM64 Launch Stack, licensing, durable state, limits, backup/restore) |
| [`INSTALL-2026.1.md`](INSTALL-2026.1.md) | 2026.1 installation licensing settings (`Licensing__Mode=Disabled`) |
| [`CUSTOMER-INSTALL.md`](CUSTOMER-INSTALL.md) | Customer installation artifact profile and quickstart validation boundaries |
| [`2026.1-add-console-to-compose-quickstart.md`](2026.1-add-console-to-compose-quickstart.md) | Serving the static Honua Console bundle against a local Compose quickstart install |
| [`UPGRADE-RUNBOOK.md`](UPGRADE-RUNBOOK.md) | Upgrading a Honua deployment between releases, contract-phase migrations, and recovery |
| [`GA-UPGRADE-QUALIFICATION.md`](GA-UPGRADE-QUALIFICATION.md) | Forward-upgrade qualification requirements and platform version surface checks |
| [`SECURITY-SUMMARY-GATE.md`](SECURITY-SUMMARY-GATE.md) | Lane-host private security tracker summary (`security-open-high` manifest input) |
| [`PATCH-BACKPORT.md`](PATCH-BACKPORT.md) | Creating `release/2026.1` and cherry-picking trunk patches via `backport-release.yml` |
| [`RELEASE-WITHDRAWAL.md`](RELEASE-WITHDRAWAL.md) | Withdrawing a published 2026.1 release |
| [`VERIFYING-RELEASE-TAGS.md`](VERIFYING-RELEASE-TAGS.md) | Verifying signed publication tags and lock signatures |

## Release engineering, compatibility, and gate contracts

| Document | Purpose |
| --- | --- |
| [`RELEASE-ENGINEERING.md`](RELEASE-ENGINEERING.md) | Core release-engineering invariants and non-negotiable gate requirements |
| [`RELEASE-PROMOTION-APPROVAL-GATE.md`](RELEASE-PROMOTION-APPROVAL-GATE.md) | Protected environment approval gate for `promote.yml` |
| [`TEST-STRATEGY.md`](TEST-STRATEGY.md) | Platform test layers, deploy targets, and what each gate proves |
| [`HYBRID-TRAIN.md`](HYBRID-TRAIN.md) | Hybrid evidence production across component repos and `release-train.yml` |
| [`BURN-IN-PROMOTION.md`](BURN-IN-PROMOTION.md) | Burn-in window, canary cadence, and promotion readiness evidence layout |
| [`CANDIDATE-RESOLUTION.md`](CANDIDATE-RESOLUTION.md) | Resolving trunk component pins via `tools/resolve_trunk_candidate.py` |
| [`CANDIDATE-PREPARATION.md`](CANDIDATE-PREPARATION.md) | Authenticating candidate manifest and matrix inputs before qualification |
| [`CLIENT-ARTIFACT-ADOPTION.md`](CLIENT-ARTIFACT-ADOPTION.md) | Reviewed adoption of published npm, PyPI, and NuGet client artifacts |
| [`COMPONENT-VERSION-DECLARATIONS.md`](COMPONENT-VERSION-DECLARATIONS.md) | Component contract and schema version declarations (`release/component-versions.json`) |
| [`SDK-SERVER-BASELINE-RULE.md`](SDK-SERVER-BASELINE-RULE.md) | Deriving minimum server versions from SDK capability baselines |
| [`SDK-SERVER-COMPATIBILITY.md`](SDK-SERVER-COMPATIBILITY.md) | Generated SDK/server compatibility and upgrade-edge table |
| [`SDK-PRODUCER-CONVERGENCE.md`](SDK-PRODUCER-CONVERGENCE.md) | Convergence rules for SDK producer revisions |
| [`CONTRACT-BREAKING-CHANGE-SUPPRESSION.md`](CONTRACT-BREAKING-CHANGE-SUPPRESSION.md) | Policy for suppressing reviewed breaking changes in `gate-contract.yml` |
| [`PROTOCOL-CERTIFICATION.md`](PROTOCOL-CERTIFICATION.md) | Protocol compliance and certification contract |
| [`INSTALLED-CLIENT-REGRESSION.md`](INSTALLED-CLIENT-REGRESSION.md) | Installed SDK, CLI, MCP proxy, and cross-client interop regression suite |
| [`CAPACITY-ENVELOPE-2026.1.md`](CAPACITY-ENVELOPE-2026.1.md) | 2026.1 capacity envelope, GA dimensions, and frozen SLO bounds |
| [`FULL-MATRIX-EVIDENCE.md`](FULL-MATRIX-EVIDENCE.md) | Authoritative CI shard evidence rules for `honua-server` |
| [`EXECUTABLE-DOCS.md`](EXECUTABLE-DOCS.md) | Executable documentation gate (`gate-executable-docs.yml`) |
| [`ACTION-PINNING.md`](ACTION-PINNING.md) | SHA pinning policy for GitHub Actions workflows |
| [`THIRD-PARTY-TRADEMARKS.md`](THIRD-PARTY-TRADEMARKS.md) | Third-party trademark usage policy and validator baseline |
| [`DEDICATED-RELEASE-RUNNER.md`](DEDICATED-RELEASE-RUNNER.md) | Admission policy for dedicated release verification runners |
| [`GRPC-PUBLICATION.md`](GRPC-PUBLICATION.md) | gRPC package publication and compatibility rules |
| [`OUTCOME-REPORTING.md`](OUTCOME-REPORTING.md) | Offline outcome cohort reporting |

## Machine-readable policy and inventory data

| File | Purpose |
| --- | --- |
| [`capabilities.yaml`](capabilities.yaml) | Advertised platform capabilities checked by `gate-docs.yml` (`tools/check_capabilities.py`) |
| [`platform-lock.v1.draft.yaml`](platform-lock.v1.draft.yaml) | Draft platform lock verified by `gate-docs.yml` and `tools/generate_compatibility_table.py` |
| [`cloud-native-client-inventory.yaml`](cloud-native-client-inventory.yaml) | Cloud-native geospatial client inventory referenced by `PROTOCOL-CERTIFICATION.md` |

## Specialized subsystem and historical / pre-v2 reference specs

These documents describe specialized subsystem producers, development harnesses,
or retired pre-v2 infrastructure retained for reference while remaining tools
and workflows finish migrating.

### Geoprocessing (GP) and DevOps producers

- [`GP-PROCESS-RELEASES.md`](GP-PROCESS-RELEASES.md) — GP process build, digest promotion, and rollback
- [`gp-devkit-artifacts.md`](gp-devkit-artifacts.md) — Installed GP devkit candidate artifact qualification
- [`gp-devkit-publication.md`](gp-devkit-publication.md) — Exact GP devkit publication rules
- [`gp-native-cancellation-observer.md`](gp-native-cancellation-observer.md) — Native GP cancellation and filesystem effects on AWS
- [`devops-native-provisioner.md`](devops-native-provisioner.md) — Native DevOps provisioning artifact prerequisite

### MCP, protocol, and client qualification specs

- [`MCP-OPERATION-AUTHORIZATION.md`](MCP-OPERATION-AUTHORIZATION.md) — MCP operation authorization qualification matrix
- [`MCP-OPS-EVENTS-PROOF.md`](MCP-OPS-EVENTS-PROOF.md) — Canonical Ops findings and event reads proof
- [`DESKTOP-SCRIPTING-QUALIFICATION.md`](DESKTOP-SCRIPTING-QUALIFICATION.md) — PyQGIS desktop scripting qualification scope
- [`PYTHON-CONTROLLED-SOURCE-BLOCKS.md`](PYTHON-CONTROLLED-SOURCE-BLOCKS.md) — Controlled Python SDK source-block runner
- [`protocol-candidate-admission.md`](protocol-candidate-admission.md) — Standalone protocol certification dispatch

### Upgrade chaos, surge drills, and retired cloud cells

- [`UPGRADE-CHAOS.md`](UPGRADE-CHAOS.md) — Database upgrade chaos hunt contract (`gate-upgrade-chaos.yml`)
- [`ECS-SURGE-DRILL.md`](ECS-SURGE-DRILL.md) — ECS disaster surge drill measurement contract
- [`AWS-UPDATE-ROLLBACK-PRODUCER.md`](AWS-UPDATE-ROLLBACK-PRODUCER.md) — AWS update and rollback rehearsal (`aws-update-rollback.yml`)
- [`RETIRED-CLOUD-CELLS.md`](RETIRED-CLOUD-CELLS.md) — Retired Terraform cloud cells and historical evidence boundary

### Agent evaluation, FOSS4G pilot, and pre-ADR-0081 development notes

- [`AGENT-WORKFLOW-EVALUATION.md`](AGENT-WORKFLOW-EVALUATION.md) — Agent workflow evaluation boundaries and local rehearsal
- [`foss4g-ai-qualification.md`](foss4g-ai-qualification.md) — FOSS4G AI pilot profile inventory and blockers
- [`foss4g-hosted-candidate.md`](foss4g-hosted-candidate.md) — Hosted candidate qualification (post-ADR-0081 MCP architecture)
- [`foss4g-pilot-budget.md`](foss4g-pilot-budget.md) — FOSS4G candidate budget amendment
- [`agent-e2e-mcp-resources.md`](agent-e2e-mcp-resources.md) — Native MCP resource transport component
- [`agent-e2e-p16-private-key-probes.md`](agent-e2e-p16-private-key-probes.md) — P16 private credential transport and item probes
- [`agent-e2e-p17-development-observer.md`](agent-e2e-p17-development-observer.md) — Historical P17 development denial observer notes
- [`ai-arc-instruction-comparison.md`](ai-arc-instruction-comparison.md) — Historical development comparison of operating instructions
