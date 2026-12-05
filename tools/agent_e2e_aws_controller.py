"""AWS installed-operator protocol fixtures and existing-cell teardown."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import select
import subprocess
import threading
import time
from datetime import datetime, timezone


class ControllerError(RuntimeError):
    pass


def run_checked(argv, *, env=None, cwd=None, timeout=1200):
    # Captured output can contain plan values or credentials. Never echo it.
    result = subprocess.run(argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise ControllerError('controller-command-failed:' + Path(argv[0]).name)
    return result.stdout


def matches_role(arn, role):
    parts = role.split(':')
    if len(parts) != 6:
        return False
    return bool(re.fullmatch(
        re.escape(f'arn:{parts[1]}:sts::{parts[4]}:assumed-role/{role.rsplit("/", 1)[-1]}/')
        + r'[A-Za-z0-9+=,.@_-]+', arn or ''))


class StdioOperator:
    """The published MCP binary, using its actual tools/list and tools/call wire."""

    def __init__(self, binary, workdir):
        self.binary, self.workdir = str(Path(binary).resolve()), Path(workdir)
        self.process = None
        self.sequence = 0
        self.lock = threading.Lock()

    def bind(self, env, module_dir, creds):
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.log = open(self.workdir / 'operator.stderr', 'w', encoding='utf-8')
        os.chmod(self.log.name, 0o600)
        self.process = subprocess.Popen([self.binary, '--mcp'], cwd=self.workdir, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, bufsize=0)
        self.pending = b''
        self.rpc('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {},
            'clientInfo': {'name': 'honua-aws-install-eval', 'version': '1'}})
        self.process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        self.process.stdin.flush()

    def rpc(self, method, params):
        with self.lock:
            self.sequence += 1
            seq = self.sequence
            request = {'jsonrpc': '2.0', 'id': seq, 'method': method, 'params': params}
            self.process.stdin.write((json.dumps(request) + '\n').encode())
            self.process.stdin.flush()
            deadline = time.monotonic() + (30 if method in ('initialize', 'tools/list') else 3000)
            while True:
                while b'\n' in self.pending:
                    raw, self.pending = self.pending.split(b'\n', 1)
                    response = json.loads(raw)
                    if response.get('id') == seq:
                        if 'error' in response:
                            raise ControllerError('operator-rpc-error')
                        return response['result']
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise ControllerError('operator-timeout')
                chunk = os.read(self.process.stdout.fileno(), 65536)
                if not chunk:
                    raise ControllerError('operator-exited')
                self.pending += chunk
                if len(self.pending) > 8 * 1024 * 1024:
                    raise ControllerError('operator-response-too-large')

    def catalog(self):
        return self.rpc('tools/list', {})

    def call(self, name, args):
        result = self.rpc('tools/call', {'name': name, 'arguments': args})
        if result.get('isError'):
            raise ControllerError('operator-tool-error')
        if isinstance(result.get('structuredContent'), dict):
            return result['structuredContent']
        for item in result.get('content', []):
            if item.get('type') == 'text':
                try:
                    return json.loads(item['text'])
                except (ValueError, KeyError):
                    continue
        raise ControllerError('operator-result-invalid')

    def close(self):
        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
            self.log.close()
            self.process.stdin.close()
            self.process.stdout.close()


class ApprovalIssuer:
    """Delegate canonicalization/signing to the shipped issuer command."""

    def __init__(self, binary, env, workdir, issuer, mode='kms-mac', environment='it'):
        if mode not in ('kms-mac', 'local-hmac-dev') or (mode == 'local-hmac-dev' and environment != 'dev'):
            raise ControllerError('approval-mode-invalid')
        self.binary, self.env, self.workdir = str(binary), env, Path(workdir)
        self.issuer, self.mode, self.environment = issuer, mode, environment

    def issue(self, plan):
        self.workdir.mkdir(parents=True, exist_ok=True)
        path = self.workdir / 'reviewed-plan.json'
        path.write_text(json.dumps(plan), encoding='utf-8')
        path.chmod(0o600)
        raw = run_checked([self.binary, '--issue-provision-approval', '--from-plan-response', str(path),
            '--action', 'apply', '--signing-mode', self.mode, '--issuer', self.issuer,
            '--stack', 'aws-ecs', '--environment', self.environment], env=self.env)
        result = json.loads(raw)
        if result.get('decision') != 'approved' or result.get('signingMode') != self.mode or not result.get('signature'):
            raise ControllerError('approval-not-signed')
        return result


class AwsController:
    """Keeps the workflow OIDC session separate from operator and issuer sessions."""

    def __init__(self, session, slot, contract, *, sleep=time.sleep):
        self.session, self.slot, self.contract, self.sleep = session, slot, contract, sleep
        self.started = datetime.now(timezone.utc)
        identity = session.client('sts').get_caller_identity()
        self.principal_arn = identity['Arn']
        from agent_e2e_aws_install import ACCOUNT, PROVISION_ROLE_ARN
        if identity['Account'] != ACCOUNT or not matches_role(identity['Arn'], PROVISION_ROLE_ARN):
            raise ControllerError('controller-principal')

    def assume(self, role, name):
        from agent_e2e_aws_install import ScopedCredentials
        if matches_role(getattr(self, 'principal_arn', None), role):
            frozen = self.session.get_credentials().get_frozen_credentials()
            response = {'AccessKeyId': frozen.access_key, 'SecretAccessKey': frozen.secret_key,
                        'SessionToken': frozen.token}
        else:
            response = self.session.client('sts').assume_role(RoleArn=role, RoleSessionName=name,
                DurationSeconds=3600)['Credentials']
        if not response['AccessKeyId'].startswith('ASIA') or not response.get('SessionToken'):
            raise ControllerError('sts-required')
        return ScopedCredentials(response['AccessKeyId'], response['SecretAccessKey'], response['SessionToken'], role)

    def observation(self, creds):
        import boto3
        caller = boto3.Session(aws_access_key_id=creds.access_key_id,
            aws_secret_access_key=creds.secret_access_key, aws_session_token=creds.session_token,
            region_name='us-east-1').client('sts').get_caller_identity()['Arn']
        # CloudTrail is eventually consistent. Only collect this unique deploy session;
        # reads use the controller, never the operator's response or deploy credentials.
        trail = self.session.client('cloudtrail')
        arns = []
        for attempt in range(6):
            arns = []
            for page in trail.get_paginator('lookup_events').paginate(StartTime=self.started,
                    LookupAttributes=[{'AttributeKey': 'AccessKeyId', 'AttributeValue': creds.access_key_id}]):
                for row in page.get('Events', []):
                    event = json.loads(row['CloudTrailEvent'])
                    identity = event.get('userIdentity', {})
                    arn = identity.get('arn', '')
                    arns.append(arn)
            if arns:
                break
            if attempt < 5:
                self.sleep(30)
        return {'callerArn': caller, 'cloudtrailArns': arns}

    def inventory(self):
        tagging = self.session.client('resourcegroupstaggingapi')
        found = set()
        # Two independent tag queries catch both canonical release-cell tag conventions.
        for key, value in [('validationRunId', self.slot['validationRunId']),
                           ('name_prefix', self.slot['namePrefix'])]:
            for page in tagging.get_paginator('get_resources').paginate(
                    TagFilters=[{'Key': key, 'Values': [value]}]):
                found.update(item['ResourceARN'] for item in page.get('ResourceTagMappingList', []))
        # IAM resources are not covered by Resource Groups Tagging API.
        iam = self.session.client('iam')
        for page in iam.get_paginator('list_roles').paginate():
            for role in page.get('Roles', []):
                tags = {t['Key']: t['Value'] for t in iam.list_role_tags(RoleName=role['RoleName'])['Tags']}
                if (tags.get('validationRunId') == self.slot['validationRunId']
                        or tags.get('name_prefix') == self.slot['namePrefix']):
                    found.add(role['Arn'])
        for page in iam.get_paginator('list_policies').paginate(Scope='Local'):
            for policy in page.get('Policies', []):
                tags = {t['Key']: t['Value'] for t in iam.list_policy_tags(PolicyArn=policy['Arn'])['Tags']}
                if (tags.get('validationRunId') == self.slot['validationRunId']
                        or tags.get('name_prefix') == self.slot['namePrefix']):
                    found.add(policy['Arn'])
        return sorted(found)

    def installed_image(self):
        cluster = self.slot['namePrefix'] + '-it-cluster'
        ecs = self.session.client('ecs')
        services = ecs.list_services(cluster=cluster)['serviceArns']
        if len(services) != 1:
            raise ControllerError('installed-service')
        description = ecs.describe_services(cluster=cluster, services=services)['services'][0]
        definition = ecs.describe_task_definition(taskDefinition=description['taskDefinition'])['taskDefinition']
        images = [c['image'] for c in definition['containerDefinitions'] if c.get('name') == 'honua']
        if len(images) != 1:
            raise ControllerError('installed-image')
        return images[0]

    def destroy(self):
        root = Path(self.slot['terraformRoot']).resolve()
        if root != Path(self.slot['iacRoot']).resolve() / 'infrastructure/terraform/examples/aws':
            raise ControllerError('teardown-root')
        # Run with the workflow's provision/reaper session, which owns the whole cell.
        # The retained variable file and backend are the ones prepared before the agent.
        run_checked(['terraform', '-chdir=' + str(root), 'init', '-input=false', '-no-color'])
        run_checked(['terraform', '-chdir=' + str(root), 'destroy', '-auto-approve',
                     '-input=false', '-no-color', '-var-file=' + self.slot['variablesFile']], timeout=2400)
        for attempt in range(6):
            remaining = self.inventory()
            if not remaining:
                return remaining
            if attempt < 5:
                self.sleep(15)
        return remaining
