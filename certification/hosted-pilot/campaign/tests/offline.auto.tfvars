# Shared inputs for the campaign's mock-provider tests.
application = {
  candidate = {
    manifest_sha256  = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    server_image     = "ghcr.io/honua-io/honua-server@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    console_image    = "ghcr.io/honua-io/honua-console@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    server_revision  = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    console_revision = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    studio_revision  = "cccccccccccccccccccccccccccccccccccccccc"
    sdk_revision     = "dddddddddddddddddddddddddddddddddddddddd"
  }
  permissions_boundary_arn = "arn:aws:iam::123456789012:policy/honua-release-pilot-offline-foundation-runtime-boundary"
  allowed_operator_cidrs   = ["192.0.2.10/32"]
  identity_redirects = {
    console_origin          = "https://console.pilot.demo.honua.io"
    edge_callback_url       = "https://console.pilot.demo.honua.io/oauth2/callback"
    edge_logout_url         = "https://console.pilot.demo.honua.io/auth/login"
    server_bff_callback_url = "https://console.pilot.demo.honua.io/admin/auth/callback"
    server_bff_logout_url   = "https://console.pilot.demo.honua.io/admin"
  }
}
region                   = "us-east-1"
account_id               = "123456789012"
name_prefix              = "honua-pilot-offline-agent"
owner                    = "offline-contract"
expires_at               = "2026-10-30T00:00:00Z"
candidate_digest         = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
permissions_boundary_arn = "arn:aws:iam::123456789012:policy/honua-release-pilot-offline-foundation-agent-boundary"
oidc_provider_arn        = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
state_admin_role_arns    = ["arn:aws:iam::123456789012:role/retained-plan", "arn:aws:iam::123456789012:role/retained-apply"]
target_domain            = "agent.pilot.demo.honua.io"
route53_zone_id          = "ZOFFLINETEST"
server_image             = "ghcr.io/honua-io/honua-server@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
controller_image = {
  uri                   = "123456789012.dkr.ecr.us-east-1.amazonaws.com/honua-pilot-offline-trusted-controller@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
  sourceSha             = "dddddddddddddddddddddddddddddddddddddddd"
  treeId                = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
  archiveSha256         = "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
  runtimeContractSha256 = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
}
managed_key_custody = {
  key_ring_key_arn   = "arn:aws:kms:us-east-1:123456789012:key/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
  connection_key_arn = "arn:aws:kms:us-east-1:123456789012:key/cccccccc-cccc-4ccc-8ccc-cccccccccccc"
}
audit_chain_secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:independent-audit-123456"
dispatch_budget = {
  state                 = { region = "us-east-1", bucket = "retained-original-accounting", table = "retained-original-head" }
  generationDigest      = "sha256:2222222222222222222222222222222222222222222222222222222222222222"
  reservationId         = "original-controller-operation"
  operationId           = "retained-controller-shared"
  basisDigest           = "sha256:3333333333333333333333333333333333333333333333333333333333333333"
  perDispatchCeilingUsd = "2"
  maximumDispatches     = 4
}
