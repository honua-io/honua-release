# Retired Terraform cloud cells

The Terraform release-cell producer and its scheduled reaper are retired. The reusable
`e2e-cloud-aws.yml` interface remains callable so existing release callers (including
`aws-update-rollback.yml`) receive an explicit failure. It reports `blocked`, has no cloud
credentials and performs no provisioning. The unused `e2e-cloud-aws-cell.yml` workflow and the manual `agent-e2e-aws-install`
dispatch trigger and stub job have been removed; pull-request operator protocol tests in
`agent-e2e-aws-install.yml` remain available without cloud access.

The direct `tools/agent_e2e_aws_install.py` preflight, bootstrap export, prepare and case
commands also report retirement. The pinned AI ARC AWS first-install stage reports
unavailable. Both profiles used Honua 2026.1-rc.1, honua-devops v2026.1.2 and historical
IaC inputs. Historical pins and offline evidence remain readable, and teardown still
requires an existing run-bound slot. These commands provide no fresh-install qualification.

Deployment evidence is assembled by the `deployment_qualification` job in
`nightly-certification.yml` using `tools/nightly_deployments.py assemble`. Retirement does
not satisfy a deployment or release gate. A caller that still requires a Terraform cell
remains blocked until its evidence contract is migrated to maintained qualification and
fresh authenticated deployment evidence passes that contract.

## Recovering existing resources

Removing a producer does not prove its resources have been deleted. The manual-only
`cloud-cell-retirement.yml` workflow remains for an authorized operator to recover a
specific retained Terraform state. It serializes recovery and refuses active legacy cloud
runs. It is neither a recurring sweep nor a replacement producer. Reconcile outstanding
resource inventory and retained state before claiming cleanup; never recreate a cell to
obtain teardown evidence.
