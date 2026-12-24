"""Names what AWS refused without repeating its message, for the services whose messages may quote a secret."""
from __future__ import annotations

import re

REFUSAL_CODES = frozenset({'AccessDenied', 'AccessDeniedException'})
# Only text from these lists ever leaves this module.
KNOWN_ACTIONS = frozenset({
    'cognito-idp:DeleteUserPool', 'cognito-idp:DescribeUserPool', 'cognito-idp:UpdateUserPool',
    'kms:Decrypt', 'kms:DescribeKey', 'kms:Encrypt', 'kms:GenerateDataKey',
    'secretsmanager:CreateSecret', 'secretsmanager:DeleteSecret', 'secretsmanager:DescribeSecret',
    'secretsmanager:GetSecretValue', 'secretsmanager:ListSecrets', 'secretsmanager:PutSecretValue',
    'ssm:DeleteParameter', 'ssm:DescribeParameters', 'ssm:GetParameter', 'ssm:ListTagsForResource',
})
KNOWN_CAUSES = (
    ('no identity-based policy allows', 'no identity-based policy allows it'),
    ('no resource-based policy allows', 'no resource-based policy allows it'),
    ('no session policy allows', 'no session policy allows it'),
    ('no permissions boundary allows', 'no permissions boundary allows it'),
    ('no service control policy allows', 'no service control policy allows it'),
    ('no VPC endpoint policy allows', 'no VPC endpoint policy allows it'),
    ('explicit deny', 'an explicit deny'),
    ('deny in a permissions boundary', 'a permissions boundary'),
    ('deny in a service control policy', 'a service control policy'),
    ('deny in a resource-based policy', 'a resource-based policy'),
    ('deny in an identity-based policy', 'an identity-based policy'),
    ('deny in a session policy', 'a session policy'),
    ('deny in a VPC endpoint policy', 'a VPC endpoint policy'),
)
REFUSED_ACTION_RE = re.compile(r'not authorized to perform: ([\w-]+:\w+)')
KMS_RE = re.compile(r'\bkms\b', re.IGNORECASE)


def refusal_kind(message: str) -> str:
    match = REFUSED_ACTION_RE.search(message)
    known = match is not None and match.group(1) in KNOWN_ACTIONS
    kinds = [f'refused action {match.group(1)}' if known else 'it names no action this tool knows']
    if KMS_RE.search(message):
        kinds.append('the message speaks of KMS')
    kinds += [said for phrase, said in KNOWN_CAUSES if phrase in message]
    return '; '.join(kinds)
