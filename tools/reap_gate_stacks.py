#!/usr/bin/env python3
"""Delete honua-gate stacks that outlived their run: cancelled runners never reach their teardown step.

With --stack and --attempt-id it is the teardown of one run's own stack, at any age.

A stack from the customer installer package keeps its CloudTrail trail and the trail's bucket when it is deleted.
The gate removes both after each delete; everything else a deleted stack left is reported, not deleted. What its
template does not document as kept, and anything that could not be read, fails the run.
An install with the default parameters turns on its own termination protection. It is turned off only for a disposable
gate stack in the gate account, and only once its run is over; any other protected gate stack past the age limit fails the run, unless tagged keep.
A drill that restores a database next to its stack tags the stack, and the restored copy is removed with it.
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

from gate_buckets import answer_unless, delete_bucket
from gate_restored_databases import remove_restored_copy, restore_names, restores_database
from gate_run_status import read_run_status, run_is_in_progress
from gate_stack_protection import require_disposable_gate_stack, turn_off_termination_protection
from gate_stacks import listed_gate_stacks
from launch_stack_aws import AwsCliAdapter, AwsCommandError, disable_deletion_protection
from launch_stack_observations import ObservationError, resource_summaries
from leftover_reads import BUCKET, manual_snapshots, parse_time
from native_ecs_attempt import describe_with_retry
from stack_leftovers import describe_leftover, remaining_resources, template_resources, undocumented

DEFAULT_REGION = 'us-east-1'
MAX_AGE = dt.timedelta(hours=6)
# No run of one install takes this long, so a run that still counts as going needs a person.
MAX_RUN_AGE = dt.timedelta(hours=24)
# A trail removal that failed after its stack was deleted is retried while the stack is this recent.
RECENT_DELETION = dt.timedelta(hours=24)
DELETION_BUDGET_SECONDS = 45 * 60
TRAIL_NAME_PREFIX = 'honua-protection-'
TRAIL_TYPE = 'AWS::CloudTrail::Trail'
BUCKET_POLICY_TYPE = 'AWS::S3::BucketPolicy'
DATABASE_TYPE = 'AWS::RDS::DBInstance'
NESTED_STACK_TYPE = 'AWS::CloudFormation::Stack'
KEEP_TAG = 'tagged keep'
NESTED_AND_PROTECTED = 'nested: its parent holds the termination protection'
NO_TRAIL = frozenset({'TrailNotFoundException'})
REAPABLE_STATUSES = frozenset({
    'CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE', 'ROLLBACK_COMPLETE',
    'CREATE_FAILED', 'ROLLBACK_FAILED', 'UPDATE_ROLLBACK_FAILED', 'DELETE_FAILED',
})
LISTED_STATUSES = sorted(REAPABLE_STATUSES | {
    'UPDATE_FAILED', 'IMPORT_COMPLETE', 'IMPORT_ROLLBACK_COMPLETE', 'IMPORT_ROLLBACK_FAILED',
    'IMPORT_IN_PROGRESS', 'IMPORT_ROLLBACK_IN_PROGRESS', 'CREATE_IN_PROGRESS', 'UPDATE_IN_PROGRESS', 'UPDATE_COMPLETE_CLEANUP_IN_PROGRESS',
    'UPDATE_ROLLBACK_IN_PROGRESS', 'UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS',
    'ROLLBACK_IN_PROGRESS', 'DELETE_IN_PROGRESS', 'REVIEW_IN_PROGRESS',
})


RunStatus = Callable[[str], str | None]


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
    removed_trails: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {'reaped': self.reaped, 'skipped': self.skipped, 'failed': self.failed,
                'remainingResources': self.leftovers, 'removedTrails': self.removed_trails}


class RetainedTrailError(RuntimeError):
    """A deleted stack's trail or trail bucket is still there, with every other resource the stack retained."""

    def __init__(self, message: str, resources: list[str]) -> None:
        super().__init__(message)
        self.resources = resources


@dataclass(frozen=True)
class Clock:
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)
    monotonic: Callable[[], float] = time.monotonic


def skip_reason(stack: dict, now: dt.datetime) -> str | None:
    tags = {item.get('Key'): item.get('Value') for item in stack.get('Tags') or []}
    status = str(stack.get('StackStatus', ''))
    if now - parse_time(stack['CreationTime']) <= MAX_AGE:
        return 'younger than 6 hours'
    if tags.get('HonuaGate') != 'true':
        return 'not tagged HonuaGate=true'
    if not tags.get('HonuaGateAttempt'):
        return 'not a disposable run stack (no HonuaGateAttempt tag)'
    if 'keep' in tags:
        return KEEP_TAG
    if stack.get('ParentId') and stack.get('EnableTerminationProtection'):
        return NESTED_AND_PROTECTED
    if status not in REAPABLE_STATUSES:
        return f'status {status}'
    return None


def _outlived_its_run_protected(stack: dict, now: dt.datetime, reason: str) -> bool:
    """A person asked for a stack tagged keep, and a nested stack is judged with its parent."""
    return bool(stack.get('EnableTerminationProtection') and now - parse_time(stack['CreationTime']) > MAX_AGE
                and reason not in (KEEP_TAG, NESTED_AND_PROTECTED))


def _describe(aws: Any, stack_ref: str) -> dict:
    stacks = describe_with_retry(aws, stack_ref).get('Stacks', [])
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


def _resources_in(aws: Any, stack_id: str, status: str) -> list[dict]:
    return [item for item in resource_summaries(aws, stack_id) if item.get('ResourceStatus') == status]


def _failed_resources(aws: Any, stack_id: str) -> list[str]:
    return sorted(item.get('LogicalResourceId', '') for item in _resources_in(aws, stack_id, 'DELETE_FAILED'))


def delete_stack(aws: Any, stack: dict, role_arn: str) -> dict:
    require_disposable_gate_stack(stack)
    stack_id = stack['StackId']
    _recover_failed_rollback(aws, stack, role_arn)
    if _describe(aws, stack_id).get('StackStatus') != 'DELETE_FAILED':
        disable_deletion_protection(aws, stack_id)
    turn_off_termination_protection(aws, _describe(aws, stack_id), role_arn)
    status = _delete_once(aws, stack_id)
    if status == 'DELETE_FAILED':
        status = _delete_once(aws, stack_id)
    if status != 'DELETE_COMPLETE':
        return {'status': status, 'failedResources': _failed_resources(aws, stack_id)}
    return {'status': status}


def database_instances(aws: Any, stack_id: str) -> list[str]:
    """The names of the database instances of a stack and its nested stacks, deleted ones included."""
    names: list[str] = []
    for item in resource_summaries(aws, stack_id):
        physical_id = item.get('PhysicalResourceId')
        if physical_id and item.get('ResourceType') == DATABASE_TYPE:
            names.append(physical_id)
        elif physical_id and item.get('ResourceType') == NESTED_STACK_TYPE:
            names += database_instances(aws, physical_id)
    return names


def retained_snapshots(aws: Any, stack_name: str, stack_id: str) -> list[dict]:
    """Manual and final snapshots of the stack's databases, asked per instance: the lane role reads no others."""
    try:
        snapshots = [snapshot for instance in database_instances(aws, stack_id)
                     for snapshot in manual_snapshots(aws, instance)]
    except (AwsCommandError, ObservationError) as error:
        return [{'stack': stack_name, 'snapshot': None, 'note': f'snapshot check unavailable: {error}'}]
    return [{'stack': stack_name, 'snapshot': item.get('DBSnapshotIdentifier'),
             'created': str(item.get('SnapshotCreateTime', ''))} for item in snapshots]


def _ref(resources: dict, logical_id: str, prop: str) -> str | None:
    """The logical id that a resource property references with Ref, if it does."""
    definition = resources.get(logical_id)
    properties = definition.get('Properties') if isinstance(definition, dict) else None
    value = properties.get(prop) if isinstance(properties, dict) else None
    return value['Ref'] if isinstance(value, dict) and isinstance(value.get('Ref'), str) else None


@dataclass(frozen=True)
class DeletedStack:
    stack_id: str
    skipped: dict[str, dict]
    resources: dict

    def trail_bucket(self, trail_id: str) -> tuple[str, str] | None:
        """The logical id and the name of the trail's bucket, when the stack retained that too."""
        bucket_id = _ref(self.resources, trail_id, 'S3BucketName')
        bucket = self.skipped.get(bucket_id)
        if bucket is None or bucket.get('ResourceType') != BUCKET:
            return None
        return bucket_id, bucket['PhysicalResourceId']

    def left_behind(self, trail_id: str) -> str:
        trail = str(self.skipped[trail_id].get('PhysicalResourceId', '')).rsplit('/', 1)[-1]
        bucket = self.trail_bucket(trail_id)
        return f'trail {trail}' + (f' and bucket {bucket[1]}' if bucket else '')

    def trail_name(self, trail_id: str) -> str:
        name = str(self.skipped[trail_id].get('PhysicalResourceId', '')).rsplit('/', 1)[-1]
        expected = TRAIL_NAME_PREFIX + self.stack_id.rsplit('/', 1)[-1]
        if name != expected:
            raise ObservationError(f"retained trail {name or '(unnamed)'} is not this stack's {expected}")
        return name


def _remove_trail(aws: Any, stack: DeletedStack, trail_id: str) -> tuple[dict, set[str]]:
    """Delete one retained trail, which stops its logging, then its bucket when the stack retained that too."""
    name, trail = stack.trail_name(trail_id), stack.skipped[trail_id]['PhysicalResourceId']
    answer_unless(aws, NO_TRAIL, 'cloudtrail', 'delete-trail', '--name', name)
    bucket = stack.trail_bucket(trail_id)
    if bucket is None:
        return {'trail': name, 'bucket': None}, {trail}
    bucket_id, bucket_name = bucket
    delete_bucket(aws, bucket_name)
    policies = {item['PhysicalResourceId'] for logical_id, item in stack.skipped.items()
                if item.get('ResourceType') == BUCKET_POLICY_TYPE
                and _ref(stack.resources, logical_id, 'Bucket') == bucket_id}
    return {'trail': name, 'bucket': bucket_name}, {trail, bucket_name, *policies}


def remove_retained_trails(aws: Any, stack_id: str) -> tuple[list[dict], set[str]]:
    """Delete the CloudTrail trail and trail bucket a deleted customer-package stack kept.

    Returns the trails removed and the physical ids of every resource that is gone with them.
    A qualification-package stack deletes its trail with the stack, so nothing is removed.
    """
    skipped = {item.get('LogicalResourceId'): item for item in _resources_in(aws, stack_id, 'DELETE_SKIPPED')}
    trail_ids = [logical_id for logical_id, item in skipped.items() if item.get('ResourceType') == TRAIL_TYPE]
    removed, handled = [], set()
    if trail_ids:
        stack = DeletedStack(stack_id, skipped, template_resources(aws, stack_id))
        for trail_id in trail_ids:
            try:
                outcome, cleaned = _remove_trail(aws, stack, trail_id)
            except (AwsCommandError, ObservationError, TimeoutError) as error:
                raise RetainedTrailError(f'{stack.left_behind(trail_id)} may still exist: {error}',
                                         sorted(map(str, skipped))) from error
            removed.append(outcome)
            handled |= cleaned
    return removed, handled


def _remove_restored_databases(aws: Any, stack: dict, report: ReapReport) -> None:
    """Remove the copies a drill restored from the stack's databases. A failure is reported and stops nothing."""
    if not restores_database(stack):
        return
    name = stack['StackName']
    try:
        problems = [problem for database_id in database_instances(aws, stack['StackId'])
                    for problem in remove_restored_copy(aws, restore_names(database_id, name))]
    except (AwsCommandError, ObservationError, TimeoutError) as error:
        problems = [f'restored databases could not be looked up: {error}']
    report.failed += [{'stack': name, 'reason': problem} for problem in problems]


def _reap_one(aws: Any, stack: dict, options: tuple[ReaperConfig, bool], report: ReapReport) -> None:
    config, dry_run = options
    name = stack['StackName']
    if dry_run:
        report.reaped.append({'stack': name, 'status': 'WOULD_DELETE'})
        return
    _remove_restored_databases(aws, stack, report)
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
    _finish_deleted(aws, stack, report)


def _finish_deleted(aws: Any, stack: dict, report: ReapReport) -> None:
    """Remove a deleted stack's retained trail, then report everything else it left. A nested stack is reported with its parent."""
    gone = _remove_trails(aws, stack, report)
    if stack.get('ParentId'):
        return
    name = stack['StackName']
    try:
        remaining = remaining_resources(aws, stack, gone)
    except (AwsCommandError, ObservationError, TimeoutError) as error:
        report.failed.append({'stack': name, 'reason': f'deleted, but {error}'})
        return
    report.leftovers += [{'stack': name, **entry} for entry in remaining]
    unexpected = undocumented(remaining)
    if unexpected:
        report.failed.append({'stack': name, 'failedResources': unexpected,
                              'reason': 'deleted, but it left what its template does not document as kept:'})


def _remove_trails(aws: Any, stack: dict, report: ReapReport) -> set[str]:
    """Remove a deleted stack's retained trail; return the physical ids of what is gone with it."""
    name = stack['StackName']
    try:
        removed, gone = remove_retained_trails(aws, stack['StackId'])
    except RetainedTrailError as error:
        report.failed.append({'stack': name, 'reason': f'deleted, but its {error}', 'failedResources': error.resources})
        return set()
    except (AwsCommandError, ObservationError, TimeoutError) as error:
        report.failed.append({'stack': name, 'reason': f'deleted, but its retained trail was not removed: {error}'})
        return set()
    report.removed_trails += [{'stack': name, **item} for item in removed]
    return gone


def _attempt_tag(stack: dict) -> str | None:
    tags = {item.get('Key'): item.get('Value') for item in stack.get('Tags') or []}
    return tags.get('HonuaGateAttempt') if tags.get('HonuaGate') == 'true' else None


def recently_deleted(aws: Any, now: dt.datetime) -> list[dict]:
    """Disposable gate stacks deleted within RECENT_DELETION, described by their unique stack id."""
    recent = [summary for summary in listed_gate_stacks(aws, ['DELETE_COMPLETE'])
              if summary.get('DeletionTime') and now - parse_time(summary['DeletionTime']) <= RECENT_DELETION]
    stacks = [_describe(aws, summary['StackId']) for summary in recent]
    return [stack for stack in stacks if _attempt_tag(stack)]


def _finish_recent_deletions(aws: Any, now: dt.datetime, report: ReapReport) -> None:
    for stack in recently_deleted(aws, now):
        _remove_restored_databases(aws, stack, report)
        _finish_deleted(aws, stack, report)


def _belongs_to_a_live_run(stack: dict, now: dt.datetime, report: ReapReport, run_status: RunStatus) -> bool:
    """A long round can outlast the age limit. A run that cannot be read may still be going, so its stack stays."""
    name = stack['StackName']
    try:
        if not run_is_in_progress(_attempt_tag(stack) or '', run_status):
            return False
    except ObservationError as error:
        report.failed.append({'stack': name, 'reason': f'not deleted: {error}'})
        return True
    report.skipped.append({'stack': name, 'reason': 'its run is still in progress'})
    if now - parse_time(stack['CreationTime']) > MAX_RUN_AGE:
        report.failed.append({'stack': name, 'reason': 'not deleted: its run is still in progress after 24 hours'})
    return True


def reap(aws: Any, options: tuple[ReaperConfig, bool], clock: Clock = Clock(),
         run_status: RunStatus = read_run_status) -> ReapReport:
    report = ReapReport()
    started, now = clock.monotonic(), clock.now()
    if not options[1]:
        _finish_recent_deletions(aws, now, report)
    for summary in listed_gate_stacks(aws, LISTED_STATUSES):
        stack = _describe(aws, summary.get('StackId') or summary['StackName'])
        reason = skip_reason(stack, now)
        if reason:
            report.skipped.append({'stack': stack['StackName'], 'reason': reason})
            if _outlived_its_run_protected(stack, now, reason):
                report.failed.append({'stack': stack['StackName'], 'reason': f'protected, and not deleted: {reason}'})
        elif _belongs_to_a_live_run(stack, now, report, run_status):
            continue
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
    if _attempt_tag(stack) != attempt_id:
        raise ObservationError(f'{name} is not a gate stack of attempt {attempt_id}')
    require_disposable_gate_stack(stack)
    return stack


def deleted_run_stack(aws: Any, name: str, attempt_id: str) -> dict | None:
    """The run's most recently deleted stack of that name, by unique id, when it carries the attempt tag."""
    deleted = [summary for summary in listed_gate_stacks(aws, ['DELETE_COMPLETE']) if summary['StackName'] == name]
    if not deleted:
        return None
    latest = max(deleted, key=lambda summary: parse_time(summary['DeletionTime']))
    stack = _describe(aws, latest['StackId'])
    return stack if _attempt_tag(stack) == attempt_id else None


def tear_down(aws: Any, run_stack: tuple[str, str], config: ReaperConfig) -> ReapReport:
    name, attempt_id = run_stack
    report = ReapReport()
    stack = owned_run_stack(aws, name, attempt_id)
    if stack is not None:
        _reap_one(aws, stack, (config, False), report)
        return report
    deleted = deleted_run_stack(aws, name, attempt_id)
    report.skipped.append({'stack': name, 'reason': 'already deleted' if deleted else 'not created'})
    if deleted:
        _remove_restored_databases(aws, deleted, report)
        _finish_deleted(aws, deleted, report)
    return report


def step_summary(report: ReapReport) -> str:
    lines = ['## honua-gate stack reaper', '', '| Stack | Outcome | Detail |', '| --- | --- | --- |']
    lines += [f"| {item['stack']} | reaped | {item['status']} |" for item in report.reaped]
    lines += [f"| {item['stack']} | skipped | {item['reason']} |" for item in report.skipped]
    lines += [f"| {item['stack']} | failed | {item['reason']} {' '.join(item.get('failedResources', []))} |"
              for item in report.failed]
    lines += [f"| {item['stack']} | {'kept' if item['accepted'] else 'left behind'} | {describe_leftover(item)} |"
              for item in report.leftovers]
    lines += [f"| {item['stack']} | removed retained trail | {item['trail']} {item['bucket'] or ''} |"
              for item in report.removed_trails]
    return '\n'.join(lines) + '\n'


def publish(report: ReapReport, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report.as_dict(), indent=2, default=str) + '\n', encoding='utf-8')
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary_path:
        with open(summary_path, 'a', encoding='utf-8') as stream:
            stream.write(step_summary(report))
    for item in report.leftovers:
        print(f"::warning::{item['stack']} left {describe_leftover(item)}")
    for item in report.failed:
        print(f"::error::{item['stack']} teardown failed: {item['reason']} {' '.join(item.get('failedResources', []))}")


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
    publish(report, args.out)
    return 1 if report.failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
