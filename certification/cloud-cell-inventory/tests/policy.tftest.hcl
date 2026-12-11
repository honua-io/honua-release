mock_provider "aws" {}

variables {
  key_ring_key_arn           = "arn:aws:kms:us-west-2:111122223333:key/00000000-0000-4000-8000-000000000001"
  connection_key_arn         = "arn:aws:kms:us-west-2:111122223333:key/00000000-0000-4000-8000-000000000002"
  transcript_signing_key_arn = "arn:aws:kms:us-west-2:111122223333:key/00000000-0000-4000-8000-000000000003"
}

override_resource {
  target = aws_iam_role_policy.inventory
  values = { id = "honua-release-cicd:release-cicd-guardrails" }
}

run "single_read_exception" {
  command = plan

  assert {
    condition     = aws_iam_role_policy.inventory.role == "honua-release-cicd" && aws_iam_role_policy.inventory.name == "release-cicd-guardrails"
    error_message = "Only the fixed standing inline policy may be adopted."
  }

  assert {
    condition = alltrue([for index, statement in local.original.Statement : statement.Sid == "DenyStandingTaggedResources" ? (
      jsonencode(local.desired.Statement[index]) == jsonencode({
        Sid       = "DenyStandingTaggedResources"
        Effect    = "Deny"
        NotAction = ["lambda:ListVersionsByFunction"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:ResourceTag/Environment" = ["cert", "demo"] } }
      })
      ) : statement.Sid == "BedrockInvokeOnlyCanaryModel" ? (
      jsonencode(local.desired.Statement[index]) == jsonencode(merge(statement, { NotResource = [
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-sonnet-5-5",
        "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5",
        "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-sonnet-5-5",
        "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-5-5",
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-sonnet-4-6",
        "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-4-6",
        "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-sonnet-4-6",
        "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-4-6",
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.openai.gpt-6.1-terra",
        "arn:aws:bedrock:us-east-1::foundation-model/openai.gpt-6.1-terra",
        "arn:aws:bedrock:us-east-2::foundation-model/openai.gpt-6.1-terra",
        "arn:aws:bedrock:us-west-2::foundation-model/openai.gpt-6.1-terra",
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-opus-5-5",
        "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-opus-5-5",
        "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-opus-5-5",
        "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-opus-5-5",
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.openai.gpt-6.1-sol",
        "arn:aws:bedrock:us-east-1::foundation-model/openai.gpt-6.1-sol",
        "arn:aws:bedrock:us-east-2::foundation-model/openai.gpt-6.1-sol",
        "arn:aws:bedrock:us-west-2::foundation-model/openai.gpt-6.1-sol",
      ] }))
      ) : statement.Sid == "CertificationRegionOnly" ? (
      jsonencode(local.desired.Statement[index]) == jsonencode(merge(statement, { NotAction = concat(statement.NotAction, [
        "kms:Encrypt", "kms:Decrypt", "kms:Sign", "kms:Verify", "kms:GetPublicKey",
      ]) }))
    ) : jsonencode(statement) == jsonencode(local.desired.Statement[index])])
    error_message = "Preserve every restriction except the version-inventory read, the canary model allowlist and the custody key region."
  }

  assert {
    condition = jsonencode(slice(local.desired.Statement, length(local.original.Statement), length(local.desired.Statement))) == jsonencode([
      {
        Sid       = "CanaryKeyRingWrapping"
        Effect    = "Allow"
        Action    = ["kms:Encrypt", "kms:Decrypt"]
        Resource  = var.key_ring_key_arn
        Condition = { StringEquals = { "kms:EncryptionContext:HonuaPurpose" = "Honua.Server.DataProtectionKeyRing.v1" } }
      },
      {
        Sid       = "CanarySavedConnectionWrapping"
        Effect    = "Allow"
        Action    = ["kms:Encrypt", "kms:Decrypt"]
        Resource  = var.connection_key_arn
        Condition = { StringEquals = { "kms:EncryptionContext:HonuaPurpose" = "Honua.Server.SavedConnection.v1" } }
      },
      {
        Sid      = "CanaryTranscriptSigning"
        Effect   = "Allow"
        Action   = ["kms:Sign", "kms:Verify", "kms:GetPublicKey"]
        Resource = var.transcript_signing_key_arn
      },
      {
        Sid         = "CustodyKmsOnlyNamedKeysOutsideCertificationRegion"
        Effect      = "Deny"
        Action      = ["kms:Encrypt", "kms:Decrypt", "kms:Sign", "kms:Verify", "kms:GetPublicKey"]
        NotResource = [var.key_ring_key_arn, var.connection_key_arn, var.transcript_signing_key_arn]
        Condition   = { StringNotEquals = { "aws:RequestedRegion" = "us-east-1" } }
      },
    ])
    error_message = "Grant only the purpose-bound custody wrapping and transcript signing on the named keys."
  }
}
