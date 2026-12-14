#!/usr/bin/env python3
"""Delete honua-gate stacks that outlived their run: cancelled runners never reach their teardown step.

With --stack and --attempt-id it is the teardown of one run's own stack, at any age.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import datetime as dt
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from launch_stack_aws import AwsCliAdapter, AwsCommandError, disable_deletion_protection
from launch_stack_observations import ObservationError

DEFAULT_REGION = 'us-east-1'
GATE_PREFIX = 'honua-gate-'
MAX_AGE = dt.timedelta(hours=6)
DELETION_BUDGET_SECONDS = 45 * 60
REAPABLE_STATUSES = frozenset({
    'CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE', 'ROLLBACK_COMPLETE',
    'CREATE_FAILED', 'ROLLBACK_FAILED', 'UPDATE_ROLLBACK_FAILED', 'DELETE_FAILED',
})
LISTED_STATUSES = sorted(REAPABLE_STATUSES | {
    'CREATE_IN_PROGRESS', 'UPDATE_IN_PROGRESS', 'UPDATE_COMPLETE_CLEANUP_IN_PROGRESS',
    'UPDATE_ROLLBACK_IN_PROGRESS', 'UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS',
    'ROLLBACK_IN_PROGRESS', 'DELETE_IN_PROGRESS', 'REVIEW_IN_PROGRESS',
})


@dataclass(frozen=True)
class ReaperConfig:
    region: str
    cfn_role_arn: str


@dataclass
class ReapReport:
    reaped: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    leftovers: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {'reaped': self.reaped, 'skipped': self.skipped, 'failed': self.failed,
                'retainedSnapshots': self.leftovers}


@dataclass(frozen=True)
class Clock:
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)
    monotonic: Callable[[], float] = time.monotonic


def _parse_time(value: Any) -> dt.datetime:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    return dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))


def listed_gate_stacks(aws: Any) -> list[dict]:
    stacks: list[dict] = []
    token = None
    while True:
        args = ['--stack-status-filter', *LISTED_STATUSES]
        if token:
            args += ['--next-token', token]
        page = aws('cloudformation', 'list-stacks', *args)
        stacks += [item for item in page.get('StackSummaries', [])
                   if str(item.get('StackName', '')).startswith(GATE_PREFIX)]
        token = page.get('NextToken')
        if not token:
            return stacks


def skip_reason(stack: dict, now: dt.datetime) -> str | None:
    tags = {item.get('Key'): item.get('Value') for item in stack.get('Tags') or []}
    status = str(stack.get('StackStatus', ''))
    if now - _parse_time(stack['CreationTime']) <= MAX_AGE:
        return 'younger than 6 hours'
    if tags.get('HonuaGate') != 'true':
        return 'not tagged HonuaGate=true'
    if not tags.get('HonuaGateAttempt'):
        return 'not a disposable run stack (no HonuaGateAttempt tag)'
    if 'keep' in tags:
        return 'tagged keep'
    if stack.get('EnableTerminationProtection'):
        return 'termination protection on'
    if status not in REAPABLE_STATUSES:
        return f'status {status}'
    return None


def _describe(aws: Any, stack_ref: str) -> dict:
    stacks = aws('cloudformation', 'describe-stacks', '--stack-name', stack_ref).get('Stacks', [])
    if len(stacks) != 1:
        raise ObservationError('Missing or ambiguous gate stack')
    return stacks[0]


def _wait_for(aws: Any, stack_id: str, waiter: str) -> None:
    try:
        aws('cloudformation', 'wait', waiter, '--stack-name', stack_id)
    except AwsCommandError:
        pass


def _recover_failed_rollback(aws: Any, stack: dict, role_arn: str) -> None:
    if stack['StackStatus'] != 'UPDATE_ROLLBACK_FAILED':
        return
    aws('cloudformation', 'continue-update-rollback', '--stack-name', stack['StackId'], '--role-arn', role_arn)
    _wait_for(aws, stack['StackId'], 'stack-rollback-complete')


def _delete_once(aws: Any, stack_id: str) -> str:
    aws('cloudformation', 'delete-stack', '--stack-name', stack_id)
    _wait_for(aws, stack_id, 'stack-delete-complete')
    return str(_describe(aws, stack_id).get('StackStatus', ''))


def _failed_resources(aws: Any, stack_id: str) -> list[str]:
    summaries = aws('cloudformation', 'list-stack-resources', '--stack-name', stack_id)
    return sorted(item.get('LogicalResourceId', '') for item in summaries.get('StackResourceSummaries', [])
                  if item.get('ResourceStatus') == 'DELETE_FAILED')


def delete_stack(aws: Any, stack: dict, role_arn: str) -> dict:
    stack_id = stack['StackId']
    _recover_failed_rollback(aws, stack, role_arn)
    if _describe(aws, stack_id).get('StackStatus') != 'DELETE_FAILED':
        disable_deletion_protection(aws, stack_id)
    status = _delete_once(aws, stack_id)
    if status == 'DELETE_FAILED':
        status = _delete_once(aws, stack_id)
    if status != 'DELETE_COMPLETE':
        return {'status': status, 'failedResources': _failed_resources(aws, stack_id)}
    return {'status': status}


def retained_snapshots(aws: Any, stack_name: str) -> list[dict]:
    try:
        response = aws('rds', 'describe-db-snapshots', '--snapshot-type', 'manual')
    except AwsCommandError as error:
        return [{'stack': stack_name, 'snapshot': None, 'note': f'snapshot check unavailable: {error}'}]
    prefix = stack_name.lower()
    return [{'stack': stack_name, 'snapshot': item.get('DBSnapshotIdentifier'),
             'created': str(item.get('SnapshotCreateTime', ''))}
            for item in response.get('DBSnapshots', [])
            if str(item.get('DBSnapshotIdentifier', '')).lower().startswith(prefix)
            or str(item.get('DBInstanceIdentifier', '')).lower().startswith(prefix)]


def _reap_one(aws: Any, stack: dict, options: tuple[ReaperConfig, bool], report: ReapReport) -> None:
    config, dry_run = options
    name = stack['StackName']
    if dry_run:
        report.reaped.append({'stack': name, 'status': 'WOULD_DELETE'})
        return
    try:
        outcome = delete_stack(aws, stack, config.cfn_role_arn)
    except (AwsCommandError, ObservationError, TimeoutError) as error:
        report.failed.append({'stack': name, 'reason': str(error)})
        return
    if outcome['status'] != 'DELETE_COMPLETE':
        report.failed.append({'stack': name, 'reason': outcome['status'],
                              'failedResources': outcome.get('failedResources', [])})
        return
    report.reaped.append({'stack': name, 'status': 'DELETE_COMPLETE'})
    report.leftovers += retained_snapshots(aws, name)


def reap(aws: Any, options: tuple[ReaperConfig, bool], clock: Clock = Clock()) -> ReapReport:
    report = ReapReport()
    started, now = clock.monotonic(), clock.now()
    for summary in listed_gate_stacks(aws):
        stack = _describe(aws, summary.get('StackId') or summary['StackName'])
        reason = skip_reason(stack, now)
        if reason:
            report.skipped.append({'stack': stack['StackName'], 'reason': reason})
        elif clock.monotonic() - started > DELETION_BUDGET_SECONDS:
            report.failed.append({'stack': stack['StackName'], 'reason': 'deletion time budget spent; next run'})
        else:
            _reap_one(aws, stack, options, report)
    return report


def owned_run_stack(aws: Any, name: str, attempt_id: str) -> dict | None:
    """The run's stack, or None when it was never created or is already deleted."""
    try:
        stack = _describe(aws, name)
    except AwsCommandError as error:
        if error.error_code == 'ValidationError':
            return None
        raise
    tags = {item.get('Key'): item.get('Value') for item in stack.get('Tags') or []}
    if tags.get('HonuaGate') != 'true' or tags.get('HonuaGateAttempt') != attempt_id:
        raise ObservationError(f'{name} is not a gate stack of attempt {attempt_id}')
    return stack


def tear_down(aws: Any, run_stack: tuple[str, str], config: ReaperConfig) -> ReapReport:
    name, attempt_id = run_stack
    report = ReapReport()
    stack = owned_run_stack(aws, name, attempt_id)
    if stack is None:
        report.skipped.append({'stack': name, 'reason': 'not created or already deleted'})
    else:
        _reap_one(aws, stack, (config, False), report)
    return report


def step_summary(report: ReapReport) -> str:
    lines = ['## honua-gate stack reaper', '', '| Stack | Outcome | Detail |', '| --- | --- | --- |']
    lines += [f"| {item['stack']} | reaped | {item['status']} |" for item in report.reaped]
    lines += [f"| {item['stack']} | skipped | {item['reason']} |" for item in report.skipped]
    lines += [f"| {item['stack']} | failed | {item['reason']} {' '.join(item.get('failedResources', []))} |"
              for item in report.failed]
    lines += [f"| {item['stack']} | retained snapshot | {item.get('snapshot') or item.get('note')} |"
              for item in report.leftovers]
    return '\n'.join(lines) + '\n'


def _publish(report: ReapReport, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report.as_dict(), indent=2, default=str) + '\n', encoding='utf-8')
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary_path:
        with open(summary_path, 'a', encoding='utf-8') as stream:
            stream.write(step_summary(report))
    for item in report.leftovers:
        print(f"::warning::{item['stack']} left a retained database snapshot: {item.get('snapshot') or item.get('note')}")
    for item in report.failed:
        print(f"::error::{item['stack']} was not deleted: {item['reason']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--region', default=DEFAULT_REGION)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--stack', help='tear down only this run stack, at any age (needs --attempt-id)')
    parser.add_argument('--attempt-id', help='the HonuaGateAttempt tag the run stack must carry')
    args = parser.parse_args(argv)
    if bool(args.stack) != bool(args.attempt_id) or (args.stack and args.dry_run):
        parser.error('--stack and --attempt-id go together, without --dry-run')
    role_arn = os.environ.get('HONUA_GATE_CFN_ROLE_ARN', '')
    if not role_arn and not args.dry_run:
        print('HONUA_GATE_CFN_ROLE_ARN is required', file=sys.stderr)
        return 2
    config = ReaperConfig(region=args.region, cfn_role_arn=role_arn)
    try:
        aws = AwsCliAdapter(config)
        report = (tear_down(aws, (args.stack, args.attempt_id), config) if args.stack
                  else reap(aws, (config, args.dry_run)))
    except (AwsCommandError, ObservationError, TimeoutError) as error:
        print(f'Gate stack reaper failed: {error}', file=sys.stderr)
        return 1
    _publish(report, args.out)
    return 1 if report.failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
