locals {
  agent_role_pattern     = "arn:aws:iam::${local.account}:role/honua-agent-*"
  workload_role_patterns = concat(["arn:aws:iam::${local.account}:role/${var.name_prefix}*"], var.enable_agent_controller ? [local.agent_role_pattern] : [])
  workload_boundary_arns = concat([aws_iam_policy.runtime_boundary.arn], var.enable_agent_controller ? [aws_iam_policy.agent_boundary[0].arn, aws_iam_policy.native_bootstrap_boundary[0].arn] : [], var.installed_controller_boundary == null ? [] : [aws_iam_policy.installed_controller_boundary[0].arn])
  deployment_state_keys  = concat([local.state_key], var.enable_agent_controller ? ["honua/hosted-pilot/${var.name_prefix}/campaign.tfstate", "honua/hosted-pilot/${var.name_prefix}/workers/*"] : [])

  # Disjoint service ARN types share one statement to stay within AWS IAM's
  # 6,144-byte managed policy ceiling without altering effective permissions.
  agent_boundary_service_actions = [
    "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability",
    "logs:CreateLogStream", "logs:PutLogEvents",
    "s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:GetBucketVersioning", "s3:ListBucket", "s3:ListBucketVersions",
    "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:ConditionCheckItem", "dynamodb:DescribeTable", "dynamodb:Query",
    "sqs:GetQueueAttributes", "sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage",
    "states:StartExecution", "states:DescribeStateMachine", "states:DescribeExecution", "states:GetExecutionHistory", "states:StopExecution",
    "events:PutTargets", "events:PutRule", "events:DescribeRule",
    "ecs:TagResource", "ecs:DescribeTasks", "ecs:StopTask"
  ]
  agent_boundary_service_resources = [
    aws_ecr_repository.controller.arn, aws_ecr_repository.worker.arn,
    "arn:aws:logs:${var.region}:${local.account}:log-group:/ecs/${var.name_prefix}*:*",
    "arn:aws:logs:${var.region}:${local.account}:log-group:/honua/agent-e2e/*:*",
    "arn:aws:s3:::honua-agent-*",
    "arn:aws:s3:::${var.name_prefix}*",
    "arn:aws:dynamodb:${var.region}:${local.account}:table/honua-agent-*",
    "arn:aws:dynamodb:${var.region}:${local.account}:table/${var.name_prefix}*-controller-*",
    "arn:aws:sqs:${var.region}:${local.account}:honua-agent-*",
    "arn:aws:states:${var.region}:${local.account}:*:honua-agent-*",
    "arn:aws:states:${var.region}:${local.account}:*:${var.name_prefix}*",
    "arn:aws:events:${var.region}:${local.account}:rule/StepFunctionsGetEventsForECSTaskRule",
    "arn:aws:ecs:${var.region}:${local.account}:task/${var.name_prefix}*/*"
  ]
  agent_model_entries = [for arn in distinct(var.controller_model_resource_arns) : {
    arn      = arn
    region   = split(":", arn)[3]
    account  = split(":", arn)[4]
    resource = join(":", slice(split(":", arn), 5, length(split(":", arn))))
  }]
  # Foundation models sharing an identical multi-region allowlist are grouped
  # under aws:RequestedRegion so only the exact reviewed models and regions pass.
  agent_foundation_model_regions = {
    for entry in local.agent_model_entries :
    entry.resource => entry.region...
    if entry.account == "" && startswith(entry.resource, "foundation-model/")
  }
  agent_foundation_region_groups = {
    for resource, regions in local.agent_foundation_model_regions :
    join(",", sort(distinct(regions))) => "arn:aws:bedrock:*::${resource}"...
    if length(distinct(regions)) > 1
  }
  agent_compact_region_keys = toset([
    for key, resources in local.agent_foundation_region_groups : key
    if length(resources) > 1
  ])
  agent_exact_model_arns = concat(
    [for entry in local.agent_model_entries : entry.arn
    if !(entry.account == "" && startswith(entry.resource, "foundation-model/"))],
    flatten([
      for resource, regions in local.agent_foundation_model_regions : [
        for region in sort(distinct(regions)) : "arn:aws:bedrock:${region}::${resource}"
      ]
      if !contains(local.agent_compact_region_keys, join(",", sort(distinct(regions))))
    ])
  )
  agent_grouped_model_statements = [
    for key in sort(keys(local.agent_foundation_region_groups)) : {
      Effect    = "Allow"
      Action    = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
      Resource  = sort(local.agent_foundation_region_groups[key])
      Condition = { StringEquals = { "aws:RequestedRegion" = split(",", key) } }
    } if contains(local.agent_compact_region_keys, key)
  ]
  agent_token_counting_arns = distinct([
    for arn in var.controller_model_resource_arns : arn
    if startswith(arn, "arn:aws:bedrock:${var.region}::foundation-model/")
  ])
  agent_boundary_policy = jsonencode({ Version = "2012-10-17", Statement = concat([
    { Sid = "NoIdentityAdministration", Effect = "Deny", Action = ["iam:Create*", "iam:Delete*", "iam:Put*", "iam:Update*", "iam:Attach*", "iam:Detach*", "iam:Set*", "iam:Tag*", "iam:Untag*", "organizations:*", "account:*"], Resource = "*" },
    { Sid = "ReadDeclaredWorkerCustody", Effect = "Allow", Action = ["iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies"], Resource = local.agent_role_pattern },
    { Sid = "ExcludeFoundationCustodyKey", Effect = "Deny", Action = "kms:*", Resource = aws_kms_key.custody.arn },
    { Effect = "Allow", Action = ["ecr:GetAuthorizationToken", "ecs:DescribeServices", "ecs:DescribeTaskDefinition", "elasticache:DescribeReplicationGroups", "rds:DescribeDBInstances", "cloudwatch:GetMetricData", "cloudwatch:GetMetricStatistics"], Resource = "*" },
    { Effect = "Allow", Action = local.agent_boundary_service_actions, Resource = local.agent_boundary_service_resources },
    { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = concat(["arn:aws:secretsmanager:${var.region}:${local.account}:secret:${var.name_prefix}*", "arn:aws:secretsmanager:${var.region}:${local.account}:secret:honua-agent-*-mcp-*"], var.runtime_secret_arns) },
    { Effect = "Allow", Action = ["secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret", "secretsmanager:ListSecretVersionIds"], Resource = ["arn:aws:secretsmanager:${var.region}:${local.account}:secret:${var.name_prefix}*/fixture/*", "arn:aws:secretsmanager:${var.region}:${local.account}:secret:${var.name_prefix}*/native-agent/*", "arn:aws:secretsmanager:${var.region}:${local.account}:secret:honua-agent-*-mcp-*"] },
    { Effect = "Allow", Action = ["kms:Decrypt", "kms:DescribeKey"], Resource = "arn:aws:kms:${var.region}:${local.account}:key/*", Condition = { StringEquals = { "kms:ViaService" = "secretsmanager.${var.region}.amazonaws.com" }, StringLike = { "aws:ResourceTag/ResetBoundary" = "${var.name_prefix}*" } } },
    { Sid = "ReadRegistrarSchedule", Effect = "Allow", Action = "scheduler:GetSchedule", Resource = "arn:aws:scheduler:${var.region}:${local.account}:schedule/${var.name_prefix}-agent-registration/${var.name_prefix}-agent-registration-reaper" },
    { Effect = "Allow", Action = "ecs:RunTask", Resource = "arn:aws:ecs:${var.region}:${local.account}:task-definition/honua-*:*", Condition = { ArnLike = { "ecs:cluster" = "arn:aws:ecs:${var.region}:${local.account}:cluster/${var.name_prefix}*" } } },
    { Effect = "Allow", Action = "ecs:ListTasks", Resource = "*", Condition = { ArnLike = { "ecs:cluster" = "arn:aws:ecs:${var.region}:${local.account}:cluster/${var.name_prefix}*" } } },
    { Effect = "Allow", Action = "iam:PassRole", Resource = [local.agent_role_pattern, "arn:aws:iam::${local.account}:role/${var.name_prefix}*"], Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } } }
    ], length(local.agent_model_entries) == 0 ? [
    { Sid = "NoUnreviewedModel", Effect = "Deny", Action = ["bedrock:*"], Resource = ["*"] }
    ] : [], length(local.agent_exact_model_arns) == 0 ? [] : [
    { Sid = "ReviewedModelsOnly", Effect = "Allow", Action = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"], Resource = local.agent_exact_model_arns }
    ], local.agent_grouped_model_statements, length(local.agent_token_counting_arns) == 0 ? [] : [
    { Sid = "ReviewedTokenCountingOnly", Effect = "Allow", Action = "bedrock:CountTokens", Resource = local.agent_token_counting_arns }
    ], length(var.runtime_kms_key_arns) == 0 ? [] : [
    { Effect = "Allow", Action = ["kms:Decrypt", "kms:DescribeKey"], Resource = var.runtime_kms_key_arns }
  ]) })
}

# Identity policies further narrow each principal to its concrete task, queues,
# secret versions and candidate. This cap cannot create resources or administer
# credentials. Workers receive no controller/SQL policies despite sharing a cap.
resource "aws_iam_policy" "agent_boundary" {
  count  = var.enable_agent_controller ? 1 : 0
  name   = "${local.foundation_prefix}-agent-boundary"
  policy = local.agent_boundary_policy
  lifecycle {
    precondition {
      # Base64 length checks UTF-8 bytes, including any escaped input values.
      condition     = length(base64encode(local.agent_boundary_policy)) <= 8192
      error_message = "Agent boundary policy exceeds the 6,144-byte AWS IAM managed policy limit; reduce reviewed model or runtime resource ARNs rather than broaden it."
    }
  }
}

resource "aws_iam_policy" "agent_read" {
  count = var.enable_agent_controller ? 1 : 0
  name  = "${local.foundation_prefix}-agent-read"
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies"], Resource = local.agent_role_pattern },
    { Effect = "Allow", Action = ["sqs:GetQueueAttributes", "sqs:ListQueueTags", "sqs:GetQueueUrl"], Resource = "arn:aws:sqs:${var.region}:${local.account}:honua-agent-*" },
    { Effect = "Allow", Action = ["dynamodb:DescribeTable", "dynamodb:DescribeContinuousBackups", "dynamodb:DescribeTimeToLive", "dynamodb:ListTagsOfResource", "dynamodb:GetResourcePolicy"], Resource = ["arn:aws:dynamodb:${var.region}:${local.account}:table/honua-agent-*", "arn:aws:dynamodb:${var.region}:${local.account}:table/${var.name_prefix}*-controller-*"] },
    { Effect = "Allow", Action = ["states:DescribeStateMachine", "states:ListTagsForResource"], Resource = ["arn:aws:states:${var.region}:${local.account}:stateMachine:honua-agent-*", "arn:aws:states:${var.region}:${local.account}:stateMachine:${var.name_prefix}*"] },
    { Effect = "Allow", Action = ["scheduler:GetSchedule", "scheduler:GetScheduleGroup", "scheduler:ListTagsForResource"], Resource = ["arn:aws:scheduler:${var.region}:${local.account}:schedule/honua-agent-*/honua-agent-*", "arn:aws:scheduler:${var.region}:${local.account}:schedule-group/honua-agent-*"] },
    { Effect = "Allow", Action = ["cloudwatch:DescribeAlarms", "cloudwatch:ListTagsForResource"], Resource = "*" },
    { Effect = "Allow", Action = ["ecr:DescribeRepositories", "ecr:GetLifecyclePolicy", "ecr:GetRepositoryPolicy", "ecr:ListTagsForResource"], Resource = [aws_ecr_repository.controller.arn, aws_ecr_repository.worker.arn] }
  ] })
}

resource "aws_iam_role_policy_attachment" "agent_read" {
  for_each   = var.enable_agent_controller ? local.lanes : toset([])
  role       = aws_iam_role.executor[each.key].name
  policy_arn = aws_iam_policy.agent_read[0].arn
}
