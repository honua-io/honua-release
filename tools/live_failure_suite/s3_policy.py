"""Safety guards and bucket-policy builders for stack-scoped S3 fault injection."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from .guards import STACK_ID_RE, InjectionGuardError, validate_stack_name

DEFAULT_STORAGE_KEY_PREFIX = "honua"
FILES_BUCKET_RESOURCE = "FilesBucket"
TASK_ROLE_RESOURCE = "TaskRole"
IAM_ROLE_NAME_RE = re.compile(r"^[A-Za-z0-9+=,.@_-]{1,64}$")
IAM_ROLE_ARN_RE = re.compile(r"^arn:(aws[a-z-]*):iam::([0-9]{12}):role/[A-Za-z0-9+=,.@_-]{1,64}$")
S3_BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
S3_DENY_STATEMENT_SID = "HonuaGateLiveFailureS3Deny"
S3_DENIED_ACTIONS = (
    "s3:GetObject",
    "s3:PutObject",
    "s3:DeleteObject",
    "s3:ListBucket",
    "s3:ListBucketMultipartUploads",
    "s3:AbortMultipartUpload",
)


@dataclass(frozen=True)
class StorageTarget:
    bucket: str
    task_role_arn: str
    key_prefix: str = DEFAULT_STORAGE_KEY_PREFIX


def resolve_storage_target(
    stack_resources: dict[str, str],
    stack_id: str,
    key_prefix: str = DEFAULT_STORAGE_KEY_PREFIX,
) -> StorageTarget:
    """Resolve the install's own S3 bucket and task role from CloudFormation resources."""
    stack_match = STACK_ID_RE.fullmatch(stack_id)
    if stack_match is None:
        raise InjectionGuardError("install stack_id must be a valid CloudFormation stack ARN")
    partition, _region, account, stack_name = stack_match.groups()
    validate_stack_name(stack_name)

    bucket = str(stack_resources.get(FILES_BUCKET_RESOURCE) or "").strip()
    if not S3_BUCKET_NAME_RE.fullmatch(bucket):
        raise InjectionGuardError(
            f"stack resource '{FILES_BUCKET_RESOURCE}' has invalid bucket '{bucket or '(missing)'}'"
        )

    role_name = str(stack_resources.get(TASK_ROLE_RESOURCE) or "").strip()
    if not IAM_ROLE_NAME_RE.fullmatch(role_name):
        raise InjectionGuardError(
            f"stack resource '{TASK_ROLE_RESOURCE}' has invalid IAM role name '{role_name or '(missing)'}'"
        )
    role_arn = f"arn:{partition}:iam::{account}:role/{role_name}"
    if IAM_ROLE_ARN_RE.fullmatch(role_arn) is None:
        raise InjectionGuardError("resolved task role ARN is malformed")
    return StorageTarget(bucket, role_arn, key_prefix.strip().strip("/"))


def _s3_deny_resources(bucket: str, partition: str) -> list[str]:
    return [f"arn:{partition}:s3:::{bucket}", f"arn:{partition}:s3:::{bucket}/*"]


def build_s3_deny_policy(
    target: StorageTarget,
    existing_policy: dict[str, Any] | None,
    partition: str = "aws",
) -> dict[str, Any]:
    """Append one task-role-scoped deny statement while keeping every existing bucket policy statement."""
    prior = strip_s3_deny_policy(existing_policy)
    statements = list(prior["Statement"]) if prior else []
    statements.append({
        "Sid": S3_DENY_STATEMENT_SID,
        "Effect": "Deny",
        "Principal": {"AWS": target.task_role_arn},
        "Action": list(S3_DENIED_ACTIONS),
        "Resource": _s3_deny_resources(target.bucket, partition),
    })
    policy = {"Version": (prior or {}).get("Version", "2012-10-17"), "Statement": statements}
    validate_s3_deny_policy(policy, target, partition)
    return policy


def validate_s3_deny_policy(policy: dict[str, Any], target: StorageTarget, partition: str = "aws") -> None:
    """Refuse a deny policy that could lock out the gate role or reach past the stack's storage bucket."""
    statements = policy.get("Statement")
    if not isinstance(statements, list):
        raise InjectionGuardError("S3 deny policy must contain a Statement list")
    matches = [item for item in statements if isinstance(item, dict) and item.get("Sid") == S3_DENY_STATEMENT_SID]
    if len(matches) != 1:
        raise InjectionGuardError(f"S3 deny policy must contain exactly one {S3_DENY_STATEMENT_SID} statement")
    stmt = matches[0]
    if stmt.get("Effect") != "Deny" or stmt.get("Principal") != {"AWS": target.task_role_arn}:
        raise InjectionGuardError("S3 deny statement must deny only the install's task role")
    if stmt.get("Resource") != _s3_deny_resources(target.bucket, partition):
        raise InjectionGuardError("S3 deny statement must scope only the install's storage bucket")
    if stmt.get("Action") != list(S3_DENIED_ACTIONS):
        raise InjectionGuardError("S3 deny statement actions do not match the expected S3 deny set")


def strip_s3_deny_policy(policy: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(policy, dict):
        return None
    raw = policy.get("Statement")
    statements = [raw] if isinstance(raw, dict) else list(raw or [])
    kept = [item for item in statements if not (isinstance(item, dict) and item.get("Sid") == S3_DENY_STATEMENT_SID)]
    return {"Version": policy.get("Version", "2012-10-17"), "Statement": kept} if kept else None
