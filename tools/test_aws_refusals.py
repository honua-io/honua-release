"""A refused call to a service whose input is secret says what was refused, in this tool's own words only."""

from __future__ import annotations

import pytest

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
