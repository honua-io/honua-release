# Private security summary gate

The `security-open-high` release promise is produced on the lane host by the lane-host
security summary script using the founder `gh` CLI login. There is no
`gate-security-private-summary.yml` CI workflow and no private tracker token or secret
stored in `honua-release` (founder ruling, 20 November 2026).

The lane-host script queries the private security tracker (the lane-host script's default)
via `gh api graphql`. The query verifies private visibility, enabled issues,
and the `severity/high` label, then reads only the total count of open issues with that
label. Maintain that label on all high findings. The script never requests finding
identifiers, titles, or bodies, suppresses API error content, and writes the sanitized
receipt (`security-open-high.json`, mode `0600`) to the private artifacts directory.

The receipt uses the release promise v2 schema (`honua.release-promise-receipt/v2`) and
contains only the allowed public fields (`schema`, `row`, `candidateId`, `executed`,
`checks`, `status`, `observedAt`, `observed`, and `openHighFindings`), as defined by
`SECURITY_SUMMARY_FIELDS` in `tools/release_promise_v2.py`. Integer zero `openHighFindings`
with zero failed checks produces `status: "pass"`; a positive count produces `status: "fail"`
and exits non-zero. Invalid candidate identity, inaccessible or public sources, missing
labels, and malformed or partial API responses fail without leaving a receipt (any earlier
receipt is removed before collection).

Wire the receipt into `gate-release-promise.yml` / `promote.yml` as a manifest input:

- Locally on the lane host: pass `--security-summary <path>` (or `SECURITY_SUMMARY_FILE`)
  pointing to the private artifacts directory file, together with `--security-summary-actor`
  (`SECURITY_SUMMARY_ACTOR=mikemcdougall`).
- In `gate-release-promise.yml`: pass `--dispatch-gate` to the lane-host script (which
  dispatches `gate-release-promise.yml` under the founder `gh` login ONLY when
  `openHighFindings == 0`, so nonzero counts are never placed in public Actions logs), or
  supply `security_summary_json` when dispatching as the founder. The workflow passes
  `SECURITY_SUMMARY_ACTOR: ${{ github.triggering_actor }}`.
- In `promote.yml` (GA promotion): nothing is passed, so the independent promotion actor does not
  deadlock with the `release-promotion` approval check (`check_release_promotion_approval.py`).
  `tools/promotion_promises.py` takes the receipt the founder supplied to the newest
  `gate-release-promise.yml` run for the promoted candidate from that run's report and evaluates it
  again: candidate, window, observed identities and zero open findings. A run that someone else
  dispatched or re-ran is ignored. The AI compliance step still reads every recent
  `gate-release-promise.yml` run, so a newer dispatch for another candidate or by a non-founder blocks
  GA promotion until the founder re-dispatches for this candidate.

`tools/release_promise_v2.py` enforces exact `candidateId` (SHA-256 of `platform-lock.json`
bytes), `executed: true`, integer `checks` (`total > 0`, `failed == 0`), `status: "pass"`,
matching `observed` identities, integer-zero `openHighFindings`, seven-day freshness, founder
actor authentication (`mikemcdougall`), and the strict `SECURITY_SUMMARY_FIELDS` allowlist
(rejecting unexpected keys). `rc_gate_window.py` imports `release_promise_v2` and rechecks the
Actions run's `triggering_actor` / `actor` at admission. Missing, stale, oversized,
unauthenticated, or malformed inputs fail closed.

Trust boundary note: because `honua-release` CI holds no private tracker token, the actor
check verifies which `gh` login dispatched `gate-release-promise.yml`, not an independent
CI query of the private tracker. Only the founder login may attest this input.
