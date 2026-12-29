#!/usr/bin/env python3
"""Fresh default Launch Stack installs for one Runs-Itself run: publish, create, tap and teardown.

The run owns three stacks: the primary install, a second install for row 3 (rows 2 and 3 each
spend the watchdog's action budget) and a notification tap that subscribes a harness-owned queue
to both installs' operations topics. Every stack carries the gate and qualification tags and an
ownership journal, so teardown deletes only what this run created.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable

import yaml

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from launch_stack_aws import STACK_CAPABILITIES, AwsCliAdapter, AwsCommandError
from launch_stack_observations import ObservationError, require, resource_summaries
from native_ecs_attempt import StackAttempt, open_attempt
from native_ecs_lifecycle import cleanup_stack
from stack_leftovers import UndocumentedLeftovers, describe_leftover

DEFAULT_REGION = 'us-east-1'
GATE_PREFIX = 'honua-gate'
WORKLOAD_BOUNDARY = 'HonuaGateWorkloadBoundary'
TEMPLATE_BUCKET_PREFIX = 'honua-gate-templates-'
TEMPLATE_PATH = Path('aws/cloudformation/container-product/deploy.yaml')
PUBLISHER_PATH = Path('aws/scripts/publish-launch-stack.py')
ROLE_ARN_RE = re.compile(r'^arn:aws:iam::([0-9]{12}):role/[A-Za-z0-9+=,.@/_-]+$')
RUN_ID_RE = re.compile(r'^[1-9][0-9]{0,19}$')
ADMIN_EMAIL_RE = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
TEMPLATE_URL_RE = re.compile(r'^https://[^\s\x00-\x1f]+/deploy\.yaml$')
QUALIFICATION_TAGS = ({'Key': 'HonuaGate', 'Value': 'true'}, {'Key': 'honua:qualification', 'Value': 'true'})
PUBLISH_TIMEOUT_SECONDS = 900


@dataclass(frozen=True)
class RunStacks:
    """Stack names for one run. The gate harness accepts honua-gate-<digits> install names only."""
    run_id: str

    @property
    def primary(self) -> str:
        return f'{GATE_PREFIX}-{self.run_id}'

    @property
    def budget(self) -> str:
        return f'{GATE_PREFIX}-{self.run_id}3'

    @property
    def tap(self) -> str:
        return f'{GATE_PREFIX}-{self.run_id}-tap'

    @property
    def installs(self) -> tuple[str, str]:
        return self.primary, self.budget


@dataclass(frozen=True)
class InstallConfig:
    run_id: str
    image: str
    cfn_role_arn: str
    admin_email: str
    harness_dir: Path
    journal_dir: Path
    region: str = DEFAULT_REGION
    attempt: str = ''
    console_bundle: Path | None = None
    qualification_template_url: str = ''
    template_suffix: str = ''

    @property
    def account(self) -> str:
        match = ROLE_ARN_RE.fullmatch(self.cfn_role_arn)
        require(match is not None, 'HONUA_GATE_CFN_ROLE_ARN must be an IAM role ARN')
        return match.group(1)

    @property
    def template_version(self) -> str:
        suffix = f'-{self.attempt}' if self.attempt else ''
        return f'qualification-{self.run_id}{suffix}{self.template_suffix}'

    @property
    def template_bucket(self) -> str:
        return TEMPLATE_BUCKET_PREFIX + self.account

    @property
    def template_url(self) -> str:
        if self.qualification_template_url:
            return self.qualification_template_url
        return (f'https://{self.template_bucket}.s3.{self.region}.amazonaws.com/'
                f'templates/{self.template_version}/deploy.yaml')


def validate_config(config: InstallConfig) -> None:
    require(RUN_ID_RE.fullmatch(config.run_id), 'run_id must be a positive integer')
    require(config.region == DEFAULT_REGION, 'Runs-Itself installs run in us-east-1')
    require(config.image.count('@sha256:') == 1, 'The server image must be pinned by digest')
    require(config.account is not None, 'Cannot derive the gate account')
    require(config.attempt == '' or RUN_ID_RE.fullmatch(config.attempt), 'attempt must be a positive integer')
    if config.qualification_template_url:
        require(TEMPLATE_URL_RE.fullmatch(config.qualification_template_url),
                'template_url must be a verified qualification deploy.yaml https URL')


def bind_gate_template(source: Path, boundary_arn: str, out: Path) -> int:
    """Write the template as JSON with the gate workload boundary on every IAM role; return the role count.

    A customer install keeps its CloudTrail trail after the stack is deleted. A gate install deletes it with the
    stack: the region allows five trails, so trails left by earlier runs would refuse the next install.
    """
    document = yaml.safe_load(source.read_text(encoding='utf-8'))
    roles = [item for item in document['Resources'].values() if item.get('Type') == 'AWS::IAM::Role']
    require(bool(roles), 'The Launch Stack template declares no IAM roles')
    for role in roles:
        role.setdefault('Properties', {})['PermissionsBoundary'] = boundary_arn
    for trail in (item for item in document['Resources'].values() if item.get('Type') == 'AWS::CloudTrail::Trail'):
        trail['DeletionPolicy'] = trail['UpdateReplacePolicy'] = 'Delete'
    out.write_text(json.dumps(document), encoding='utf-8')
    return len(roles)


def install_parameters(config: InstallConfig) -> list[str]:
    """Template defaults except what the gate account requires: names, the candidate image and the admin."""
    return [
        f'ParameterKey=NamePrefix,ParameterValue={GATE_PREFIX}',
        f'ParameterKey=ServerImageUri,ParameterValue={config.image}',
        f'ParameterKey=AdminEmail,ParameterValue={config.admin_email}',
    ]


def tap_template(queue_name: str, topic_arns: list[str]) -> dict:
    subscriptions = {
        f'Subscription{index}': {
            'Type': 'AWS::SNS::Subscription',
            'Properties': {'Protocol': 'sqs', 'TopicArn': arn, 'Endpoint': {'Fn::GetAtt': ['Tap', 'Arn']}},
        }
        for index, arn in enumerate(topic_arns, 1)
    }
    return {
        'AWSTemplateFormatVersion': '2010-09-09',
        'Description': 'Runs-Itself notification tap: a harness-owned queue subscribed to the gate operations topics',
        'Resources': {
            'Tap': {'Type': 'AWS::SQS::Queue', 'Properties': {
                'QueueName': queue_name, 'SqsManagedSseEnabled': True, 'MessageRetentionPeriod': 86400}},
            'TapPolicy': {'Type': 'AWS::SQS::QueuePolicy', 'Properties': {
                'Queues': [{'Ref': 'Tap'}],
                'PolicyDocument': {'Version': '2012-10-17', 'Statement': [{
                    'Effect': 'Allow', 'Principal': {'Service': 'sns.amazonaws.com'},
                    'Action': 'sqs:SendMessage', 'Resource': {'Fn::GetAtt': ['Tap', 'Arn']},
                    'Condition': {'ArnEquals': {'aws:SourceArn': topic_arns}}}]}}},
            **subscriptions,
        },
        'Outputs': {'TapQueueUrl': {'Value': {'Ref': 'Tap'}}},
    }


def _attempt(config: InstallConfig, stack_name: str) -> StackAttempt:
    return StackAttempt(config.journal_dir / f'{stack_name}.json', stack_name, config.account,
                        config.region, config.run_id)


def _tags(owned: Any) -> list[str]:
    return [f'Key={tag["Key"]},Value={tag["Value"]}' for tag in (*QUALIFICATION_TAGS, *owned.tags)]


def _create(aws: Any, config: InstallConfig, stack_name: str, arguments: list[str]) -> str:
    with open_attempt(_attempt(config, stack_name), config.image) as owned:
        require(not owned.replay, f'{stack_name} was already created by this run')
        owned.begin_create()
        response = aws('cloudformation', 'create-stack', '--stack-name', stack_name, *arguments,
                       '--role-arn', config.cfn_role_arn, '--client-request-token', owned.token,
                       '--tags', *_tags(owned))
        stack_id = response.get('StackId', '')
        require(isinstance(stack_id, str) and bool(stack_id), f'CreateStack returned no StackId for {stack_name}')
        owned.observe(aws, stack_id=stack_id)
        return stack_id


def failure_reasons(aws: Any, stack_id: str, limit: int = 4) -> str:
    """The first resources that failed, oldest first, with CloudFormation's reasons, redacted."""
    from run_runs_itself_qualification import redact
    try:
        events = aws('cloudformation', 'describe-stack-events', '--stack-name', stack_id).get('StackEvents', [])
    except AwsCommandError:
        return 'stack events unreadable'
    failed = [f"{event.get('LogicalResourceId')}: {event.get('ResourceStatusReason')}"
              for event in reversed(events)
              if str(event.get('ResourceStatus', '')).endswith('_FAILED') and event.get('ResourceStatusReason')]
    return redact('; '.join(failed[:limit])) or 'no failed resource event'


def _wait_created(aws: Any, stack_id: str, stack_name: str) -> dict:
    try:
        aws('cloudformation', 'wait', 'stack-create-complete', '--stack-name', stack_id)
    except AwsCommandError as error:
        raise ObservationError(f'{stack_name} did not reach CREATE_COMPLETE: {error}; '
                               f'{failure_reasons(aws, stack_id)}') from None
    stacks = aws('cloudformation', 'describe-stacks', '--stack-name', stack_id).get('Stacks', [])
    require(len(stacks) == 1 and stacks[0].get('StackStatus') == 'CREATE_COMPLETE',
            f'{stack_name} did not reach CREATE_COMPLETE')
    return stacks[0]


def _topic_arn(aws: Any, stack_id: str, stack_name: str) -> str:
    topics = [item['PhysicalResourceId'] for item in resource_summaries(aws, stack_id)
              if item.get('LogicalResourceId') == 'OpsTopic' and item.get('PhysicalResourceId')]
    require(len(topics) == 1, f'{stack_name} has no operations topic')
    return topics[0]


def publish_template(config: InstallConfig, run: Callable[..., Any] = subprocess.run) -> None:
    bound = config.journal_dir / 'deploy.bound.json'
    boundary = f'arn:aws:iam::{config.account}:policy/{WORKLOAD_BOUNDARY}'
    bind_gate_template(config.harness_dir / TEMPLATE_PATH, boundary, bound)
    publish_bound_template(config, bound, run)


def publish_bound_template(config: InstallConfig, bound: Path, run: Callable[..., Any] = subprocess.run) -> None:
    """Publish a gate-bound template, with its fault switch, to the gate account's private template bucket."""
    console = ['--console-bundle', str(config.console_bundle)] if config.console_bundle else []
    completed = run([
        sys.executable, str(config.harness_dir / PUBLISHER_PATH),
        '--bucket', config.template_bucket, '--version', config.template_version,
        '--region', config.region, '--template', str(bound),
        '--qualification-faults', '--private-bucket', *console,
    ], capture_output=True, text=True, timeout=PUBLISH_TIMEOUT_SECONDS, check=False)
    require(completed.returncode == 0,
            f'Publishing the qualification template failed with exit code {completed.returncode}')


def install(config: InstallConfig, aws: Any, publish: Callable[[InstallConfig], None] = publish_template) -> dict:
    validate_config(config)
    require(ADMIN_EMAIL_RE.fullmatch(config.admin_email), 'HONUA_GATE_ADMIN_EMAIL must be an email address')
    config.journal_dir.mkdir(parents=True, exist_ok=True)
    account, region = aws.scope()
    require((account, region) == (config.account, config.region),
            'Caller account or region differs from the gate CloudFormation role')
    stacks = RunStacks(config.run_id)
    if not config.qualification_template_url:
        publish(config)
    arguments = ['--template-url', config.template_url, '--capabilities', *STACK_CAPABILITIES,
                 '--parameters', *install_parameters(config)]
    created = {name: _create(aws, config, name, arguments) for name in stacks.installs}
    for name, stack_id in created.items():
        _wait_created(aws, stack_id, name)
    topics = [_topic_arn(aws, created[name], name) for name in stacks.installs]
    body = config.journal_dir / 'tap.json'
    body.write_text(json.dumps(tap_template(stacks.tap, topics)), encoding='utf-8')
    tap_id = _create(aws, config, stacks.tap, ['--template-body', f'file://{body}'])
    tap = _wait_created(aws, tap_id, stacks.tap)
    outputs = {item.get('OutputKey'): item.get('OutputValue') for item in tap.get('Outputs', [])}
    require(bool(outputs.get('TapQueueUrl')), 'The notification tap exposes no queue URL')
    return {'runId': config.run_id, 'primary': stacks.primary, 'budget': stacks.budget, 'tap': stacks.tap,
            'tapQueueUrl': outputs['TapQueueUrl']}


class TeardownIncomplete(ObservationError):
    """Some stack was not proven deleted; `results` still holds the outcome of each one."""

    def __init__(self, message: str, results: dict[str, dict]) -> None:
        super().__init__(message)
        self.results = results


class _TapAdapter:
    """The tap has no install protection to lower before deletion."""

    def __init__(self, aws: Any) -> None:
        self._aws = aws

    def __call__(self, *command: str) -> dict:
        return self._aws(*command)


def _delete_owned(aws: Any, adapter: Any, owned: Any) -> dict:
    retained = owned.retained_arn()
    try:
        stack = owned.observe(aws, stack_id=retained)
    except AwsCommandError as error:
        if retained is None and error.error_code == 'ValidationError':
            return {'stackStatus': 'NOT_CREATED'}
        raise
    cleanup = cleanup_stack(adapter, owned, stack)
    return {'stackStatus': cleanup['stackStatus'], 'remainingResources': cleanup['remainingResources']}


def teardown(config: InstallConfig, aws: Any, only: str = '') -> dict[str, dict]:
    """Delete every stack this run began creating (or just `only`), the tap first; report each outcome and leftover."""
    validate_config(config)
    stacks = RunStacks(config.run_id)
    names = (stacks.tap, *stacks.installs)
    require(not only or only in names, f'{only} is not a stack of run {config.run_id}')
    results: dict[str, dict] = {}
    errors: list[str] = []
    for name in (only,) if only else names:
        attempt = _attempt(config, name)
        if not attempt.journal.exists():
            results[name] = {'stackStatus': 'NOT_STARTED'}
            continue
        adapter = _TapAdapter(aws) if name == stacks.tap else aws
        try:
            with open_attempt(attempt, config.image) as owned:
                if not owned.replay:
                    results[name] = {'stackStatus': 'NOT_STARTED'}
                    continue
                results[name] = _delete_owned(aws, adapter, owned)
        except (ObservationError, AwsCommandError, OSError, TimeoutError, ValueError) as error:
            errors.append(f'{name}: {error}')
            left = {'remainingResources': error.remaining} if isinstance(error, UndocumentedLeftovers) else {}
            results[name] = {'stackStatus': 'DELETE_NOT_CONFIRMED', 'reason': str(error), **left}
    if errors:
        raise TeardownIncomplete('Teardown incomplete: ' + '; '.join(errors), results)
    return results


def _report_teardown(results: dict[str, dict], out: Path | None) -> None:
    for name, result in results.items():
        print(f"{name}: {result['stackStatus']}")
        for entry in result.get('remainingResources', []):
            print(f"{name}: {'its template keeps' if entry['accepted'] else 'left behind'} {describe_leftover(entry)}")
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(results, indent=2) + '\n', encoding='utf-8')


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('install', 'publish', 'teardown'))
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--image', required=True)
    parser.add_argument('--harness', type=Path, required=True)
    parser.add_argument('--journal-dir', type=Path, required=True)
    parser.add_argument('--out', type=Path,
                        help='install: write the run stack names and tap queue here; publish: the template URL; '
                             'teardown: what each deleted stack left')
    parser.add_argument('--stack', default='', help='teardown: delete only this stack of the run')
    parser.add_argument('--region', default=DEFAULT_REGION)
    parser.add_argument('--attempt', default='', help='publish: the run attempt, so a re-run publishes a new version')
    parser.add_argument('--console-bundle', type=Path,
                        help='publish: honua-console-<version>.zip with its .zip.json receipt beside it')
    parser.add_argument('--template-url', default='',
                        help='install: verified qualification package deploy.yaml URL; skips per-run publish')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, env: dict[str, str] | None = None) -> int:
    import os
    args = _parse_args(argv)
    values = os.environ if env is None else env
    config = InstallConfig(
        run_id=args.run_id, image=args.image, cfn_role_arn=values.get('HONUA_GATE_CFN_ROLE_ARN', ''),
        admin_email=values.get('HONUA_GATE_ADMIN_EMAIL', ''), harness_dir=args.harness,
        journal_dir=args.journal_dir, region=args.region, attempt=args.attempt,
        console_bundle=args.console_bundle, qualification_template_url=args.template_url,
    )
    try:
        if args.command == 'publish':
            validate_config(config)
            require(args.out is not None, 'publish needs --out')
            config.journal_dir.mkdir(parents=True, exist_ok=True)
            publish_template(config)
            args.out.write_text(config.template_url + '\n', encoding='utf-8')
            print(f'Published the harness Launch Stack template as {config.template_version}')
            return 0
        aws = AwsCliAdapter(config)
        if args.command == 'install':
            stacks = install(config, aws)
            require(args.out is not None, 'install needs --out')
            args.out.write_text(json.dumps(stacks, indent=2) + '\n', encoding='utf-8')
            print(f'Installed {stacks["primary"]}, {stacks["budget"]} and {stacks["tap"]}')
        else:
            try:
                results = teardown(config, aws, args.stack)
            except TeardownIncomplete as error:
                _report_teardown(error.results, args.out)
                raise
            _report_teardown(results, args.out)
    except (ObservationError, AwsCommandError, OSError, TimeoutError, ValueError) as error:
        print(f'Runs-Itself install {args.command} failed: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
