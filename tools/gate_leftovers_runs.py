"""Runs the leftover tool against the fake account the way its workflow does."""
from __future__ import annotations

from functools import cached_property
import json

import clean_gate_leftovers as tool
from gate_leftovers.records import digest
from gate_leftovers_fake import GATE

RESTORED_SECRETS = 'RestoreSecretArns'


class Runs:
    """Runs the tool the way the workflow does and reads the private files it writes."""

    def __init__(self, aws, root):
        self.aws, self.root = aws, root
        self.approved = root / 'candidates.json'

    @cached_property
    def gate(self):
        return self.aws.add_stack(GATE)

    def list(self):
        self.code = tool.main(['--out-dir', str(self.root)], self.aws)
        self.items = {item['identifier']: item for item in json.loads(self.approved.read_text())['items']}
        kept = json.loads((self.root / 'kept.json').read_text())['kept']
        self.kept = {item['identifier']: item['reason'] for item in kept}
        self.details = {item['identifier']: item['detail'] for item in kept}
        self.sha256 = digest(self.approved.read_bytes())
        return self

    def delete(self, kind, *extra):
        out = self.root / 'delete'
        code = tool.main(['--out-dir', str(out), 'delete', '--approved-list', str(self.approved),
                          '--approved-sha256', self.sha256, '--resource-type', kind, *extra], self.aws)
        self.results = self.outcomes()
        return code

    def outcomes(self):
        written = self.root / 'delete/outcomes.json'
        if not written.exists():
            return {}
        return {item['item']['identifier']: item['result'] for item in json.loads(written.read_text())['outcomes']}


def pass_parameter(aws, value, key=RESTORED_SECRETS):
    """Give the long-lived stack, whose name has no gate prefix, this parameter."""
    aws.stacks[0]['Parameters'] = [{'ParameterKey': key, 'ParameterValue': value}]


def leave_everything(aws, stack):
    return {
        'rds-snapshot': aws.leave_snapshot(stack), 'backup-vault': aws.leave_vault(stack),
        's3-bucket': aws.leave_bucket(stack), 'log-group': aws.leave_log_group(stack),
        'ssm-parameter': aws.leave_parameter(stack), 'cognito-user-pool': aws.leave_pool(stack),
        'secret': aws.leave_secret(stack), 'kms-key': aws.leave_key(stack), 'iam-role': aws.leave_role(stack)}
