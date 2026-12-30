#!/bin/bash
# Registers this task with Systems Manager, so that AWS FIS can kill a process in it, and removes the registration when
# the task stops. Follows the script in the AWS FIS guide for ECS task actions; the tags and limits are the gate's own.
set -euo pipefail

clean_up() {
  if [[ -n "${activation_id:-}" ]]; then
    aws ssm delete-activation --activation-id "$activation_id" || echo "activation $activation_id is left behind" >&2
  fi
  if [[ -f /var/lib/amazon/ssm/registration ]]; then
    node="$(jq -er .ManagedInstanceID /var/lib/amazon/ssm/registration)"
    aws ssm deregister-managed-instance --instance-id "$node" || echo "managed node $node is left behind" >&2
  fi
  if [[ -n "${agent:-}" ]]; then kill -TERM "$agent"; fi
}
trap clean_up TERM INT

dnf install --assumeyes --quiet jq procps psmisc awscli
task_arn="$(curl --fail --silent --show-error "$ECS_CONTAINER_METADATA_URI_V4/task" | jq -er .TaskARN)"
AWS_DEFAULT_REGION="$(cut -d: -f4 <<<"$task_arn")"
export AWS_DEFAULT_REGION
activation="$(aws ssm create-activation --iam-role "$AGENT_ROLE_NAME" --registration-limit 1 \
  --expiration-date "$(date --utc --date '+10 minutes' +%Y-%m-%dT%H:%M:%SZ)" \
  --tags Key=HonuaGate,Value=true Key=honua:chaos-target,Value=true "Key=honua:stack-name,Value=$GATE_STACK_NAME" \
    "Key=ECS_TASK_ARN,Value=$task_arn" Key=FAULT_INJECTION_SIDECAR,Value=true)"
activation_id="$(jq -er .ActivationId <<<"$activation")"
amazon-ssm-agent -register -id "$activation_id" -code "$(jq -er .ActivationCode <<<"$activation")" \
  -region "$AWS_DEFAULT_REGION"
unset activation
amazon-ssm-agent &
agent=$!
wait "$agent"
