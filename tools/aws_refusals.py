"""Names what AWS refused without repeating its message, for the services whose messages may quote a secret."""
from __future__ import annotations

from dataclasses import dataclass
import re

REFUSAL_CODES = frozenset({'AccessDenied', 'AccessDeniedException'})
# Only text from these lists ever leaves this module.
KNOWN_ACTIONS = frozenset({
    'cloudformation:CreateChangeSet', 'cloudformation:DeleteChangeSet', 'cloudformation:DescribeChangeSet',
    'cloudformation:DescribeStackEvents', 'cloudformation:DescribeStacks', 'cloudformation:ExecuteChangeSet',
    'cloudformation:ListStackResources', 'cloudwatch:DescribeAlarmHistory', 'cloudwatch:DescribeAlarms',
    'cognito-idp:DeleteUserPool', 'cognito-idp:DescribeUserPool', 'cognito-idp:UpdateUserPool',
    'ecs:DescribeServiceDeployments', 'ecs:DescribeServiceRevisions', 'ecs:DescribeServices', 'ecs:DescribeTasks',
    'ecs:ListServiceDeployments', 'ecs:ListTasks', 'elasticloadbalancing:DescribeTargetHealth',
    'fis:GetExperiment', 'fis:GetExperimentTemplate', 'fis:ListExperimentResolvedTargets',
    'fis:ListExperimentTemplates', 'fis:StartExperiment', 'fis:StopExperiment', 'fis:TagResource',
    'kms:Decrypt', 'kms:DescribeKey', 'kms:Encrypt', 'kms:GenerateDataKey',
    'logs:FilterLogEvents', 'rds:DescribeDBInstances', 'rds:DescribeEvents',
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
REFUSED_RESOURCE_RE = re.compile(r'not authorized to perform: [\w-]+:\w+ on resource: (\S+)')
ARN_RE = re.compile(r'arn:aws[a-z-]{0,10}:([a-z-]{2,25}):[a-z0-9-]{0,20}:(?:[0-9]{12})?:([A-Za-z-]{2,25})[:/](.*)')
EVERY_RESOURCE = '*'
KNOWN_RESOURCE_KINDS = frozenset({
    ('cloudformation', 'changeSet'), ('cloudformation', 'stack'), ('cloudwatch', 'alarm'), ('ecs', 'cluster'),
    ('ecs', 'service'), ('ecs', 'service-deployment'), ('ecs', 'service-revision'), ('ecs', 'task'),
    ('elasticloadbalancing', 'targetgroup'), ('fis', 'action'), ('fis', 'experiment'), ('fis', 'experiment-template'),
    ('kms', 'key'), ('logs', 'log-group'), ('rds', 'db'), ('secretsmanager', 'secret'),
})
# The readable part of a name: the words of a logical id before what CloudFormation generated, or the gate's own prefix.
READABLE_NAME_RES = (
    re.compile(r'((?:[A-Z][a-z]{2,15}){2,6})-[A-Za-z0-9]{12}(?:-(?:[A-Za-z0-9]{6}|\?{6}))?'),
    re.compile(r'(?:/honua/)?(honua-gate)-[0-9].*'),
)
KMS_RE = re.compile(r'\bkms\b', re.IGNORECASE)


def refusal_kind(message: str) -> str:
    match = REFUSED_ACTION_RE.search(message)
    known = match is not None and match.group(1) in KNOWN_ACTIONS
    kinds = [f'refused action {match.group(1)}' if known else 'it names no action this tool knows']
    if KMS_RE.search(message):
        kinds.append('the message speaks of KMS')
    kinds += [said for phrase, said in KNOWN_CAUSES if phrase in message]
    return '; '.join(kinds)


@dataclass(frozen=True)
class Refusal:
    """A call AWS refused: the action, and the kind and name of the resource with every generated part masked."""

    action: str
    resource: str = ''

    def __str__(self) -> str:
        return f"AWS refused the suite's own role {self.action} on {self.resource or 'a resource this tool does not know'}"


def named_refusal(message: str, called: str) -> Refusal:
    """What the message says was refused; an action that is not listed goes by the call this tool made itself."""
    match = REFUSED_ACTION_RE.search(message)
    known = match is not None and match.group(1) in KNOWN_ACTIONS
    return Refusal(match.group(1) if known else called, _masked_resource(message))


def _masked_resource(message: str) -> str:
    named = REFUSED_RESOURCE_RE.search(message)
    if named is None:
        return ''
    if named.group(1) == EVERY_RESOURCE:
        return 'every resource'
    arn = ARN_RE.fullmatch(named.group(1))
    if arn is None or (arn.group(1), arn.group(2)) not in KNOWN_RESOURCE_KINDS:
        return ''
    readable = [found.group(1) for form in READABLE_NAME_RES if (found := form.fullmatch(arn.group(3)))]
    return f'{arn.group(2)}:{readable[0]}-*' if readable else f'{arn.group(2)}:*'
