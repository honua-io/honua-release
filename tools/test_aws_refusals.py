"""A refused call to a service whose input is secret says what was refused, in this tool's own words only."""

from __future__ import annotations

import pytest

from aws_refusals import named_refusal
from launch_stack_aws import aws_error_text

USER = "User: arn:aws:sts::999999999999:assumed-role/Gate/run"
SECRET = "arn:aws:secretsmanager:us-east-1:999999999999:secret:hunter2-AbCdEf"
UNNAMED = "it names no action this tool knows"


def said(text: str, service: str = "secretsmanager", code: str = "AccessDeniedException") -> str:
    return aws_error_text(service, f"\nAn error occurred ({code}) when calling the PutSecretValue operation: {text}\n")


@pytest.mark.parametrize(("text", "expected"), [
    (f"{USER} is not authorized to perform: secretsmanager:PutSecretValue on resource: {SECRET} because no "
     "identity-based policy allows the secretsmanager:PutSecretValue action",
     "refused action secretsmanager:PutSecretValue; no identity-based policy allows it"),
    (f"{USER} is not authorized to perform: kms:GenerateDataKey on resource: {SECRET} because no resource-based "
     "policy allows the kms:GenerateDataKey action",
     "refused action kms:GenerateDataKey; the message speaks of KMS; no resource-based policy allows it"),
    (f"{USER} is not authorized to perform: secretsmanager:PutSecretValue on resource: {SECRET} with an explicit "
     "deny in a permissions boundary",
     "refused action secretsmanager:PutSecretValue; an explicit deny; a permissions boundary"),
    ("Access to KMS is not allowed", f"{UNNAMED}; the message speaks of KMS"),
    (f"{USER} is not authorized to perform: secretsmanager:PutSecretValueForHunter2", UNNAMED),
    ("hunter2", UNNAMED),
])
def test_a_refusal_names_the_action_and_the_kind_of_policy(text, expected):
    assert said(text) == expected


@pytest.mark.parametrize("service", ["cognito-idp", "secretsmanager", "ssm"])
def test_nothing_of_the_message_itself_is_repeated(service):
    text = f"{USER} is not authorized to perform: hunter2:Hunter2 on resource: {SECRET} because hunter2 said no to KMS"
    answer = said(text, service, "AccessDenied")
    assert answer == f"{UNNAMED}; the message speaks of KMS"


def test_another_error_of_such_a_service_still_adds_nothing():
    assert said("KMS kms:Decrypt hunter2", code="ValidationException") == ""
    assert said("KMS kms:Decrypt hunter2", code="hunter2AccessDenied") == ""


ARN = "arn:aws:{}:us-east-1:999999999999:{}"


@pytest.mark.parametrize(("resource", "shown"), [
    (ARN.format("secretsmanager", "secret:ApplicationDatabaseCredenti-a1B2c3D4e5F6-g7H8i9"),
     "secret:ApplicationDatabaseCredenti-*"),
    (ARN.format("cloudformation", "stack/honua-gate-41234567890-LaunchStack-A1B2/1111-22"), "stack:honua-gate-*"),
    (ARN.format("logs", "log-group:/honua/honua-gate-41234567890:log-stream:x"), "log-group:honua-gate-*"),
    ("*", "every resource"),
    (SECRET, "secret:*"),
    (ARN.format("secretsmanager", "secret:hunter2"), "secret:*"),
    (ARN.format("secretsmanager", "hunter:hunter2"), ""),
    (ARN.format("hunter", "secret:hunter2"), ""),
    ("hunter2", ""),
])
def test_a_refused_resource_is_named_by_its_kind_and_only_the_readable_part_of_its_name(resource, shown):
    refusal = named_refusal(
        f"{USER} is not authorized to perform: secretsmanager:PutSecretValue on resource: {resource} because hunter2",
        "secretsmanager put-secret-value")
    assert (refusal.action, refusal.resource) == ("secretsmanager:PutSecretValue", shown)
    assert "hunter2" not in str(refusal) and "9999" not in str(refusal)


def test_an_action_that_is_not_listed_goes_by_the_call_that_was_made():
    refusal = named_refusal(f"{USER} is not authorized to perform: hunter2:Hunter2 on resource: {SECRET}", "ssm get-parameter")
    assert refusal.action == "ssm get-parameter"
