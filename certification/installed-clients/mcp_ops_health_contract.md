# Original Ops health primary execution

This release-owned producer covers the existing `ops_health` tool and Ops health
resource for the installed canonical SDK and Inspector: four original rows.
It preserves the original82 denominator and grants no qualification from source
controls or offline vectors.

Each authenticated live read is bracketed by independent observations of the
owned loopback PostgreSQL fixture. One read-only snapshot hashes every durable
job row (version, status and record) in the candidate's job store. The oracle
derives status/backend buckets independently and rejects missing records,
fabricated zero queues, changing records within a bracket, wrong database/fixture
identity, and absent or contradictory evidence postures. The probe never writes.

The actual health response must expose every check the product registers for a
PostgreSQL deployment, with database, feature-change outbox and audit chain healthy,
truthful worst-status rollup, supported section shapes, and complete live health
and queue evidence. Other sections retain their actual unavailable, partial or
not-configured posture. Fresh sessions, exact private credential binding, typed
invalid arguments, unknown resource and anonymous refusals are required.

Known fields stay strict: a missing required field or a wrong type refuses the
answer. A field this validator does not know is accepted. The proof lists it by
name, never by value, in `newFieldsSinceValidator`, and the run prints it.
`geoprocessing.failedLast24h` must agree with its kinds and the overall status,
and cannot exceed the failed jobs in the store. A count that is too low is not
detected. `database.errorRate` is null when too few requests were measured.

With pool data, a server that names its replica and is not the only one, or does
not know the count, must report the database source as `partial` with the reason
`incompleteCoverage`. The proof lists partial sections in `partialSections`.

After an owned same-container restart the producer invokes both clients' health
surfaces again with fresh sessions and newly bracketed store observations. It
checks live recomputation with newer timestamps and unchanged source/image
identity. Health is computed on demand; this does not establish persisted health
snapshots, cross-replica history, deployment success, or operational mutation.
Absent runtime dependencies or actual Inspector invocation wire remain NONPASS.
