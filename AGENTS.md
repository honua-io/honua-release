# honua-release: agent instructions

Platform release contracts and admission: adopt a candidate using frozen manifest,
compatibility matrix and `platform-lock.json` bytes; prove the 15 required rows in
`certification/release-promise.v2.json` using authenticated producer receipts; publish
only after admission. Keep server SHA, image digest and candidate lock digest distinct.
Overview: `README.md`; release promise v2 guide: `certification/RELEASE-PROMISE.md`;
docs index: `docs/README.md`.

## Commands (from `.github/workflows/manifest-validate.yml`, the required `validate` check)
```bash
python3 -m pip install -r tools/requirements-validation.txt
python3 tools/check_action_pins.py                     # every action pinned to a SHA
python3 tools/check_workflow_pipes.py                 # no pipe without pipefail in a workflow step
python3 tools/validate_platform.py                     # manifest + matrix + release-promise v2 coherence
python3 tools/validate_customer_install_manifest.py customer-install-manifest.json
python3 tools/validate_compatibility_ledger.py compatibility-ledger.v1.yaml
python3 tools/coverage_audit.py --check
python3 -m pytest tools/ -q                            # local tools subset
python3 -m pytest certification/agent-ops -q           # operate harness; own process, not mixed with e2e/
```
CI runs the tools and selected e2e self-tests through six `tools/self_test_partitions.py run`
jobs, then requires `tools/self_test_partitions.py verify` to conserve their execution receipts.
Run the steps that cover what you changed; the workflow lists the rest.

## Invariants
- **AI proposes, the pipeline disposes.** Release gates live in GitHub Actions and must be
  able to fail; no human or AI overrides them. A gate that can't fail is worse than no gate.
- **Do not grant AI release autonomy until the gates can't lie** (real gates and real
  telemetry first; `docs/RELEASE-ENGINEERING.md`).
- **The manifest and matrix declare candidate pins and compatibility rules.** Retain their
  certified bytes with the platform lock; declarations alone do not prove installed readiness.
  Narrowing a matrix range without a contract-version bump fails.
- **`customer-install-manifest.json` is published, not internal.** honua-site copies it
  byte-for-byte to `https://honua.io/data/customer-install-manifest.json`. Its pins must match
  `platform-manifest.yaml` (release-candidate profiles always use current pins; only the
  preserved pre-cut rehearsal uses its integrity-bound historical record, owner decision 19).
  It validates against `schemas/customer-install-manifest.v1.schema.json`.
- The `Commit hygiene` workflow (org reusable `commit-hygiene.yml`) rejects any commit not
  authored by the repository owner or carrying a `Co-Authored-By:` or "Generated with" line.

## Read before you act
- Release promise v2 contract and candidate admission: `certification/RELEASE-PROMISE.md`,
  `certification/release-promise.v2.json`, `docs/README.md`.
- Candidate lock and the six release gates: `docs/RELEASE-GATES.md`, `certification/release-gates.v1.json`.
- Cutting or promoting a release: `docs/RELEASE-CUT-CHECKLIST.md`, `docs/HYBRID-TRAIN.md`,
  `docs/RELEASE-PROMOTION-APPROVAL-GATE.md`.
- Operating envelope and upgrade procedures: `docs/2026.1-operating-envelope.md`,
  `docs/UPGRADE-RUNBOOK.md`.
- Component version declarations and SDK/server baselines: `docs/COMPONENT-VERSION-DECLARATIONS.md`,
  `docs/SDK-SERVER-BASELINE-RULE.md`.
- Adding or changing a workflow action: `docs/ACTION-PINNING.md`.
- Test layers and what each gate proves: `docs/TEST-STRATEGY.md`.

## Review guidelines
Reviews (people, Codex, Claude) judge the lines a PR adds or changes by Robert C. Martin's *Clean Code*
and cite smell codes ([rubric](https://github.com/honua-io/.github/blob/main/clean-code/RUBRIC.md)). The
`Clean code` PR check enforces what a tool can decide; `quality-exception: <reason>` in the PR body is logged.

BLOCKING:
- G5 duplication: search first; reuse or consolidate, never copy a handler, parser or validator.
- C1 history, ticket/PR refs or reviewer notes in code; C2-C4 obsolete, redundant or rambling comments;
  C5 commented-out code. Comment only what the code cannot say.
- XML doc comments (`///`) in application code; published SDKs keep at most a one-line `<summary>`
  on public members.
- N1 names that hide intent; F1 more than 3 parameters; F2 output arguments; F3 boolean flag arguments.
- Over budget with no reason in the PR: functions ~40 lines or 2 nesting levels; classes, files ~400 lines.

WARNING: the rubric's other smells (N2-N7, G6-G36, T1-T9), e.g. G25 magic numbers or G12
single-implementation interfaces.

<!-- fleet:begin v3 sha256=95ff51cee927879da9034c353eb59cbc82b6d5498e144307eb0ebf0cab21d724 -->
## Fleet rules (all Honua repos)

Generated from the org fleet-rules source; do not edit this block. Start with org skill `honua-system-map`.

1. Author commits as the repository owner's configured git identity. No AI attribution in commits or PR bodies.
2. Use a separate worktree per task, off the default branch, on durable disk. Include current trunk before opening a PR. No shared-checkout edits or git stash; preserve work with commits.
3. Run .NET builds and tests only through the approved remote build-host shims. Never fall back to a local build. See org skill `honua-build-host`.
4. Commit and push completed work; keep existing branches, commits and worktrees until their retention rules permit cleanup.
5. Claim work before starting, reread the issue and current lane rulings, and release the claim after completion. See org skill `honua-dev-loop`.
6. Reserve PR capacity. A PR closes at least one issue (except trunk-red, security-tracker, main-named) in one area: 1 to 5 fixes, about 600 changed product lines. Caps and exceptions: see current lane rulings.
7. Target the default branch with the repository's PR template and conventional title. Never force-push or use an admin merge.
8. Run pre-PR checks, obtain one independent review of the final head, and resolve every review thread. Merge on green required checks; arm auto-merge where enforced checks support it. See org skill `honua-pr-flow`.
9. Read failed required-check logs and fix in one push. For red trunk, fix forward or revert within the repository's current ruling deadline; see org skills `honua-red-pr` and `honua-trunk-red`.
10. Never commit secrets, deployment identifiers, private repository names or infrastructure details. Security findings belong in the private tracker. Archived repos get no issues or PRs; public instructions name org skills only.
<!-- fleet:end -->
