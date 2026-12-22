# `rc.2` to `rc.3` Snapshot-Restore Revert Procedure

Upgrading from `rc.2` to `rc.3` applies migrations `237` and `260`, which are reader-incompatible with `rc.2`. An image-only rollback back to `rc.2` cannot read the migrated schema and is refused at startup.

Starting from the `rc.3` baseline forward, schema changes follow the two-step expand/contract rule (additive expand first; contract only after release acceptance). The single `rc.2` to `rc.3` transition therefore requires a tested snapshot restore rather than image-only revert.

## Required Verification Steps (Isolated Test Stack)

1. Capture a baseline database snapshot and object-storage checksum at `rc.2` before upgrading.
2. Execute the `rc.2` to `rc.3` upgrade on the isolated test stack (`honua-gate-*`).
3. Confirm image-only rollback to `rc.2` is blocked by the reader-incompatible migrations (`237`, `260`).
4. Restore the database snapshot into a clean instance and attach the matching object-storage state.
5. **Boot the Honua server** against the restored database and object storage (data-only restore checks are rejected).
6. Verify:
   - `/healthz/ready` returns HTTP `200`.
   - Read and write smoke checks pass through the live service surface.
   - Database feature counts/checksums and object-storage checksums match the pre-snapshot baseline.
   - Prior credentials and sessions are invalidated or rotated per the restore procedure.
   - Observed RTO is within the configured ceiling.
7. Run teardown under `if: always()` and assert zero leaked stacks and zero leaked manual snapshots.

## Evidence Verification

Validate the resulting `honua.cfn-upgrade-dr-proof/v2` artifact with:

```bash
python3 tools/booted_restore_proof.py \
  --server-sha <40-hex> \
  --server-digest sha256:<64-hex> \
  --arm64-digest sha256:<64-hex> \
  --prior-server-digest sha256:<64-hex> \
  --platform-lock-digest sha256:<64-hex> \
  --proof proof/booted-restore-proof.json \
  --receipts-out receipts
```

Live execution requires scheduled test-stack authorization. Do not dispatch resource-creating workflows without approval.
