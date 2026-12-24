# Launch Stack restore and upgrade drills

`produce-cfn-upgrade-dr-proof.yml` runs one of two drills on throwaway installs in the gate account. It runs from trunk
only, deletes what it created, and turns red when anything is left.

Both drills install the throwaway copy of the customer template that the installer builds at the harness commit, not a
published package. The upgrade drill keeps that template and changes the server image only, so a release that changes the
template is not proven by it.

## Restore drill

It needs no earlier release. The drill:

1. installs the candidate, imports a small layer and attaches a file to one feature;
2. snapshots the database;
3. creates a second stack from the snapshot, with the restore parameters a customer uses, and waits until its server
   has stopped;
4. deletes the restored sign-in sessions and secrets, and copies the files, from a small stack next to it;
5. opens the restored server and compares its features and the file with the source;
6. checks that the restored server refuses the source's session, and its API key once that is revoked;
7. deletes the three stacks and the snapshot.

The proof earns two receipts. `operates-restore` holds the time the database restore took, at most 15 minutes.
`recovery-operates-restore` holds the whole time, from asking for the restore to a server that answers with the data.

ECS starts one server task when the restored stack is created, before the stack scales to zero. Step 4 therefore runs
after a first, short start of the server on the restored database.

## Upgrade drill

It installs the last promoted release from that release's own template, moves the stack to the candidate's template and
image through a change set, and returns to the earlier template and image. Both installer commits come from the release
manifests, and the proof records the template the stack ran at each point. The drill reads the layer the whole time, and
one failed read fails it. Without an earlier promoted release the drill stops before it installs
anything, and no upgrade receipt exists.

## Verify a proof

```bash
python3 tools/booted_restore_proof.py --manifest platform-manifest.yaml --platform-lock-digest sha256:... \
  --proof cfn-upgrade-dr-proof.json --receipts-out receipts
python3 tools/cfn_upgrade_proof.py --manifest platform-manifest.yaml --platform-lock-digest sha256:... \
  --prior-manifest finalized-manifest.yaml --proof cfn-upgrade-dr-proof.json --receipts-out receipts
```

`gate-dr.yml` and `gate-upgrade.yml` run the same verifiers when they are given the drill's run id.
