#!/usr/bin/env python3
"""Fail-closed driver for AWS Runs-Itself live fault qualification on a fresh default install.

Every required row runs and is reported, pass or fail, with its recovery minutes, the harness's
error and the SNS message ids the harness-owned notification tap received during the row.
A row whose fault's event cannot be shown to reach the ops inbox is NOT_VERIFIED, which is not a pass.
The proof passes only when every row passes and the operations email subscription is confirmed.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import datetime as dt
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from alert_delivery_verifier import find_unredacted_fields
from emit_live_promise_receipts import OPERATES_IDS, SHA_RE
from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError, require
from run_launch_stack_qualification import (
    DEFAULT_SERVER_IMAGE_REPO, inspect_ghcr_image, validate_candidate_identity, verify_image_measurement,
)
import installer_package
from round_receipts import deployed_template_sha256, packaged_template_sha256
from runs_itself_aws import (
    MetricPendingError, drain_tap, email_subscription_confirmed, make_aws_client, notices_in_window,
    tap_subscription_confirmed,
    operations_topic, verify_inbox_clean, verify_row_channels_healthy, verify_row_notifications,
    verify_stack_candidate_binding,
)

DEFAULT_REGION = 'us-east-1'
GATE_TIMEOUT_SECONDS = 5400
NOTIFICATION_POLL_ATTEMPTS = 6
NOTIFICATION_POLL_SECONDS = 30
# SQS message counts can lag by a minute or more, so the inbox must read empty four times in a row, over 90 seconds.
INBOX_EMPTY_READS = 4
# Eight minutes: a message the server fails to handle stays hidden for two, and this allows two such retries.
INBOX_MAX_READS = 17
GATE_STACK_RE = re.compile(r'^honua-gate-[1-9][0-9]*$')
RELEASE_TIERS = ('rc', 'ga')
TAP_QUEUE_RE = re.compile(r'^https://sqs\.us-east-1\.amazonaws\.com/[0-9]{12}/honua-gate-[0-9]+-tap$')
REQUIRED_ROWS = (1, 2, 3, 4, 5, 6, 9, 10, 11, 12)
ROW_TO_OPERATES_ID = {row: f'operates-{row}' for row in REQUIRED_ROWS[:-1]} | {12: 'operates-12-notify'}
UNATTENDED_ROWS = frozenset({1, 2, 3, 5, 6})
# The alarm, or else the watchdog stage, whose notice each row's fault owes the operations topic. Rows 5 and 6 owe
# none: their events reach only OpsEvents, while OpsAlarmSiteDown stays OK.
ROW_ALARMS = {1: 'SiteDown', 4: 'DatabaseStorage', 10: 'SiteDown'}
ROW_WATCHDOG_STAGES = {2: 'diagnosed:server_wedged', 3: 'diagnosed:database_stopped', 9: 'probe_blocked',
                       11: 'diagnosed:database_stopped', 12: 'needs_person'}
# The server consumes OpsEvents and lists only findings that are still open, so nothing shows afterwards that an
# alarm or deployment event reached the inbox. Watchdog incident notices can be followed there by incident id.
INBOX_UNTRACEABLE = 'no source ties an ops-inbox event to this fault'
RESTORED_ROWS = frozenset({2, 3, 4, 5, 6, 9, 10, 11, 12})
# The observation in which each NotifyOnly row's receipt names its watchdog incident.
INCIDENT_FLAGS = {11: 'notify_only_diagnosed', 12: 'human_needed_notified'}
RUN_ID_RE = re.compile(r'^[1-9][0-9]{0,19}$')
PARTIAL_ROWS = 'rows-partial.json'
# The proof is a public artifact: account ids, ARNs and queue URLs never reach it.
REDACTIONS = (re.compile(r'arn:aws[a-z-]*:[^\s\'",)]*'), re.compile(r'https://sqs\.[^\s\'",)]*'),
              re.compile(r'\b[0-9]{12}\b'))
STDERR_TAIL_CHARS = 2000
ERROR_CHARS = 600


class InboxNotVerifiedError(ObservationError):
    """The row passed, but its fault's event was not shown to reach the ops inbox."""


CAUGHT = (ObservationError, AwsCommandError, ValueError, OSError, TimeoutError, KeyError, TypeError)


@dataclass(frozen=True)
class RunsItselfConfig:
    server_sha: str
    server_digest: str
    platform_lock_digest: str
    stack_name: str
    gate_script: Path
    artifacts_dir: Path
    output_dir: Path
    budget_stack_name: str = ''
    tap_queue_url: str = ''
    harness_sha: str = ''
    run_id: str = ''
    region: str = DEFAULT_REGION
    image_repo: str = DEFAULT_SERVER_IMAGE_REPO
    release_tier: str = 'rc'
    qualification_package: Path | None = None


@dataclass(frozen=True)
class RunsItselfDeps:
    aws: Any
    inspect_image: Callable[[RunsItselfConfig], Any]
    run_gate: Callable[[list[str]], subprocess.CompletedProcess]
    verify_notifications: Callable[[Any, str, tuple[dt.datetime, dt.datetime]], dict]
    utc_now: Callable[[], dt.datetime]
    read_tap: Callable[[list[dict]], None]
    email_confirmed: Callable[[], bool]
    tap_confirmed: Callable[[], bool] = lambda: False
    sleep: Callable[[float], None] = time.sleep
    verify_channels_healthy: Callable[[Any, str, tuple[dt.datetime, dt.datetime]], dict] = verify_row_channels_healthy
    verify_inbox: Callable[[Any, str], None] = verify_inbox_clean
    tap_notices: list[dict] = field(default_factory=list)


def validate_config(config: RunsItselfConfig) -> None:
    validate_candidate_identity(config)
    require(config.release_tier in RELEASE_TIERS, 'release_tier must be rc or ga')
    require(GATE_STACK_RE.fullmatch(config.stack_name),
            'stack_name must match ^honua-gate-[1-9][0-9]*$')
    if config.budget_stack_name:
        require(GATE_STACK_RE.fullmatch(config.budget_stack_name),
                'budget_stack_name must match ^honua-gate-[1-9][0-9]*$')
        require(config.budget_stack_name != config.stack_name,
                'budget_stack_name must differ from stack_name')
    require(config.region == DEFAULT_REGION, 'Runs-Itself qualification requires us-east-1')
    require(TAP_QUEUE_RE.fullmatch(config.tap_queue_url), 'tap_queue_url must be the run notification tap queue')
    require(SHA_RE.fullmatch(config.harness_sha), 'harness_sha must be the 40-character installer harness commit')
    require(RUN_ID_RE.fullmatch(config.run_id), 'run_id must be the run that installed the stacks')


def configured_stacks(config: RunsItselfConfig) -> list[str]:
    stacks = [config.stack_name]
    if config.budget_stack_name:
        stacks.append(config.budget_stack_name)
    return stacks


def target_stack_for_row(config: RunsItselfConfig, row: int) -> str:
    return config.budget_stack_name if row == 3 and config.budget_stack_name else config.stack_name


def _is_positive_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _has_observation(observations: list[dict], key: str) -> bool:
    return any(isinstance(item, dict) and item.get(key) is True for item in observations)


def _validate_row_specific_evidence(row: int, observations: list[dict]) -> None:
    if row == 1:
        require(_has_observation(observations, 'service_recovered_without_capacity_change'),
                'Row 1 receipt missing service_recovered_without_capacity_change evidence')
    if row in RESTORED_ROWS:
        require(_has_observation(observations, 'fault_restored'),
                f'Row {row} receipt missing fault_restored confirmation')
    if row in UNATTENDED_ROWS:
        require(not _has_observation(observations, 'started_by_harness'),
                f'Unattended row {row} required manual harness recovery')
    if row in INCIDENT_FLAGS:
        flag = INCIDENT_FLAGS[row]
        require(_has_observation(observations, flag) and _has_observation(observations, 'zero_mutations_observed'),
                f'Row {row} receipt missing {flag} or zero-mutation evidence')
        require(isinstance(receipt_incident(observations, flag), str),
                f'Row {row} receipt missing the incident id')


def receipt_incident(observations: list[dict], flag: str) -> str | None:
    matching = [item for item in observations if isinstance(item, dict) and item.get(flag) is True]
    return matching[-1].get('incident_id') if matching else None


def validate_row_receipt(row: int, receipt: dict) -> float:
    require(isinstance(receipt, dict), f'Row {row} receipt must be a JSON object')
    require(receipt.get('row') == row, f'Row {row} receipt row field mismatch')
    require(receipt.get('executed') is True, f'Row {row} was not executed')
    result = str(receipt.get('result', ''))
    require(result.startswith('OBSERVED_'), f'Row {row} did not reach an OBSERVED_ status: {result}')
    recovery = receipt.get('recovery_minutes')
    require(_is_positive_number(recovery), f'Row {row} receipt missing positive recovery_minutes')
    observations = receipt.get('observations')
    require(isinstance(observations, list) and len(observations) > 0,
            f'Row {row} receipt missing observations')
    _validate_row_specific_evidence(row, observations)
    return float(recovery)


def _load_single_receipt(row: int, stack_name: str, row_dir: Path) -> dict:
    matches = sorted(row_dir.glob(f'row-{row}-{stack_name}-*.json'))
    require(len(matches) == 1, f'Expected exactly one receipt for row {row} on {stack_name}')
    return json.loads(matches[0].read_text(encoding='utf-8'))


def _try_verify(verify_call: Callable[[], dict]) -> dict | None:
    try:
        return verify_call()
    except MetricPendingError:
        return None


def _poll_verification(verify_call: Callable[[], dict], deps: RunsItselfDeps) -> dict:
    for attempt in range(1, NOTIFICATION_POLL_ATTEMPTS + 1):
        evidence = _try_verify(verify_call)
        if evidence is not None:
            return evidence
        if attempt < NOTIFICATION_POLL_ATTEMPTS:
            deps.sleep(NOTIFICATION_POLL_SECONDS)
    return verify_call()


def _wait_fresh_metric_minute(stack_name: str, last_end: dict[str, dt.datetime], deps: RunsItselfDeps) -> dt.datetime:
    now = deps.utc_now()
    previous = last_end.get(stack_name)
    if previous is None:
        return now
    next_minute = previous.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    if now < next_minute:
        deps.sleep((next_minute - now).total_seconds() + 1.0)
        now = max(deps.utc_now(), next_minute)
    return now


def _is_row1_sub_alarm_recovery(row: int, receipt: dict) -> bool:
    return (row == 1
            and receipt.get('result') == 'OBSERVED_SUB_ALARM_RECOVERY'
            and _has_observation(receipt.get('observations') or [], 'recovered_before_alarm'))


def _format_gate_failure(row: int, completed: subprocess.CompletedProcess) -> str:
    tail = (getattr(completed, 'stderr', None) or '').strip()[-400:]
    base = f'Gate harness failed on row {row} with exit code {completed.returncode}'
    return f'{base}: {tail}' if tail else base


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        for pattern in REDACTIONS:
            value = pattern.sub('<redacted>', value)
    return value


def _row_notices(stack_name: str, window: tuple[dt.datetime, dt.datetime], deps: RunsItselfDeps) -> list[dict]:
    deps.read_tap(deps.tap_notices)
    return notices_in_window(deps.tap_notices, stack_name, window)


def _fault_started(receipt: dict) -> dt.datetime:
    for item in receipt.get('observations') or []:
        if isinstance(item, dict) and isinstance(item.get('fault_started_at'), str):
            return dt.datetime.fromisoformat(item['fault_started_at'].replace('Z', '+00:00'))
    raise ObservationError('The receipt has no fault_started_at, so no notice can be tied to its fault')


def _is_owed_notice(row: int, stack_name: str, notice: dict) -> bool:
    if row in ROW_ALARMS:
        return notice.get('state') == 'ALARM' and notice.get('alarm') == f'{stack_name}-ops-{ROW_ALARMS[row]}'
    return isinstance(notice.get('incidentId'), str) and notice.get('stage') == ROW_WATCHDOG_STAGES[row]


def _required_notices(row: int, receipt: dict, scope: tuple[str, list[dict]]) -> list[dict]:
    """The notices this row's fault owes the operations topic, sent after the fault began."""
    stack_name, notices = scope
    started = _fault_started(receipt)
    owed = [item for item in notices if _is_owed_notice(row, stack_name, item)
            and dt.datetime.fromisoformat(item['timestamp'].replace('Z', '+00:00')) >= started]
    if row in INCIDENT_FLAGS:
        incident = receipt_incident(receipt['observations'], INCIDENT_FLAGS[row])
        owed = [item for item in owed if item['incidentId'] == incident]
    if not owed:
        expected = ROW_ALARMS.get(row) or ROW_WATCHDOG_STAGES[row]
        raise MetricPendingError(f'No {expected} notice for this fault reached the notification tap')
    return owed


def _verify_topic(receipt: dict, scope: tuple[str, tuple[dt.datetime, dt.datetime]],
                  deps: RunsItselfDeps) -> list[dict]:
    """The notices the row's fault owes the operations topic, or every notice when it owes none."""
    row, (stack_name, window) = receipt['row'], scope
    if _is_row1_sub_alarm_recovery(row, receipt):
        deps.verify_channels_healthy(deps.aws, stack_name, window)
        return _row_notices(stack_name, window, deps)
    _poll_verification(lambda: deps.verify_notifications(deps.aws, stack_name, window), deps)
    if row not in ROW_ALARMS and row not in ROW_WATCHDOG_STAGES:
        return _row_notices(stack_name, window, deps)
    return _poll_verification(lambda: {'notices': _required_notices(
        row, receipt, (stack_name, _row_notices(stack_name, window, deps)))}, deps)['notices']


def _wait_until_inbox_settles(stack_name: str, deps: RunsItselfDeps) -> None:
    empty_reads = 0
    for read in range(INBOX_MAX_READS):
        if read:
            deps.sleep(NOTIFICATION_POLL_SECONDS)
        try:
            deps.verify_inbox(deps.aws, stack_name)
            empty_reads += 1
        except MetricPendingError as error:
            empty_reads, pending = 0, error
        if empty_reads == INBOX_EMPTY_READS:
            return
    raise MetricPendingError(f'the inbox did not stay empty: {pending}')


def _verify_inbox(row: int, scope: tuple[str, list[dict]], deps: RunsItselfDeps) -> dict:
    """Evidence that the ops inbox took the incident notices, given those already seen on the operations topic."""
    stack_name, notices = scope
    if row not in ROW_WATCHDOG_STAGES:
        raise InboxNotVerifiedError(f'Row {row} ops inbox not verified: {INBOX_UNTRACEABLE}')
    try:
        _wait_until_inbox_settles(stack_name, deps)
    except CAUGHT as error:
        raise InboxNotVerifiedError(f'Row {row} ops inbox not verified: {error}') from error
    return {'inboxVerified': True, 'inboxIncidentIds': sorted({item['incidentId'] for item in notices})}


def _topic_evidence(receipt: dict, notices: list[dict]) -> dict:
    row = receipt['row']
    unredacted = find_unredacted_fields(notices)
    require(not unredacted, f'Row {row} notification tap contains unredacted fields: {"; ".join(unredacted)}')
    owes_notice = row in ROW_ALARMS or row in ROW_WATCHDOG_STAGES
    return {'notificationVerified': owes_notice and not _is_row1_sub_alarm_recovery(row, receipt),
            'snsMessageIds': [item['messageId'] for item in notices]}


def _save_stderr(row_dir: Path, completed: subprocess.CompletedProcess) -> str:
    stderr = getattr(completed, 'stderr', None) or ''
    (row_dir / 'gate-stderr.txt').write_text(stderr, encoding='utf-8')
    return stderr.strip()[-STDERR_TAIL_CHARS:]


def _receipt_or_none(row: int, stack_name: str, row_dir: Path) -> dict | None:
    try:
        return _load_single_receipt(row, stack_name, row_dir)
    except (ObservationError, OSError, ValueError):
        return None


def _execute_row(row: int, config: RunsItselfConfig, deps: RunsItselfDeps) -> tuple[dict | None, dict, dt.datetime]:
    """Run one row; report it whatever happens. Returns the receipt, the proof entry and the row's end."""
    stack_name = target_stack_for_row(config, row)
    row_dir = config.artifacts_dir / f'row-{row}'
    row_dir.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable, str(config.gate_script), 'run', str(row),
        '--stack', stack_name, '--region', config.region,
        '--execute', '--artifacts', str(row_dir),
    ]
    entry: dict[str, Any] = {'status': 'FAIL', 'stackName': stack_name, 'inboxVerified': False}
    window_start = deps.utc_now()
    try:
        completed = deps.run_gate(command)
    except (OSError, subprocess.SubprocessError) as error:
        return None, {**entry, 'error': redact(f'Gate harness did not run: {error}')[:ERROR_CHARS]}, deps.utc_now()
    window_end = deps.utc_now()
    entry['exitCode'] = completed.returncode
    entry['endedAt'] = window_end.isoformat()
    stderr_tail = _save_stderr(row_dir, completed)
    receipt = _receipt_or_none(row, stack_name, row_dir)
    if isinstance(receipt, dict):
        entry['result'] = str(receipt.get('result', ''))
        if _is_positive_number(receipt.get('recovery_minutes')):
            entry['recoveryMinutes'] = float(receipt['recovery_minutes'])
        if isinstance(receipt.get('error'), dict):
            entry['harnessError'] = redact(receipt['error'])
        if receipt.get('person_minutes') is not None:
            entry['personMinutes'] = receipt['person_minutes']
    try:
        require(completed.returncode == 0, _format_gate_failure(row, completed))
        require(receipt is not None, f'Expected exactly one receipt for row {row} on {stack_name}')
        entry['recoveryMinutes'] = validate_row_receipt(row, receipt)
        notices = _verify_topic(receipt, (stack_name, (window_start, window_end)), deps)
        entry.update(_topic_evidence(receipt, notices))
        entry.update(_verify_inbox(row, (stack_name, notices), deps), status='PASS')
    except InboxNotVerifiedError as error:
        entry.update(status='NOT_VERIFIED', error=redact(str(error))[:ERROR_CHARS])
    except CAUGHT as error:
        entry['error'] = redact(str(error))[:ERROR_CHARS]
        if stderr_tail and completed.returncode != 0:
            entry['stderrTail'] = redact(stderr_tail)
    return receipt, entry, window_end


def compute_unattended_person_minutes(rows: dict[str, dict]) -> int | float | None:
    total = 0.0
    for row in sorted(UNATTENDED_ROWS):
        minutes = rows.get(ROW_TO_OPERATES_ID[row], {}).get('personMinutes')
        if type(minutes) not in (int, float) or not math.isfinite(minutes) or minutes < 0:
            return None
        total += float(minutes)
    return 0 if total == 0.0 else total


def _verify_candidate_stacks(config: RunsItselfConfig, deps: RunsItselfDeps) -> dict:
    measurement = deps.inspect_image(config)
    verify_image_measurement(config, measurement)
    candidate = {
        'server_digest': config.server_digest,
        'platform_digests': measurement.platform_digests,
    }
    installs = {}
    for stack_name in configured_stacks(config):
        verify_stack_candidate_binding(deps.aws, stack_name, candidate)
        installs[stack_name] = install_identity(deps.aws, stack_name, config.run_id)
    return installs


def installed_template_identity(aws: Any, stack_name: str, qualification_package: Path | None = None) -> dict:
    """The hash of the template the stack was created from.

    When a verified qualification package directory is supplied, the stack's original template body
    must match that package's deploy.yaml or qualification fails closed.
    """
    if qualification_package is not None:
        package_template = (qualification_package / installer_package.ENTRY_TEMPLATE).read_bytes()
        deployed = aws('cloudformation', 'get-template', '--stack-name', stack_name, '--template-stage', 'Original')
        try:
            return {'qualificationTemplateSha256': packaged_template_sha256(deployed, package_template)}
        except ValueError as error:
            raise ObservationError(f'{stack_name}: {error}') from None
    try:
        deployed = aws('cloudformation', 'get-template', '--stack-name', stack_name, '--template-stage', 'Original')
        return {'templateSha256': deployed_template_sha256(deployed)}
    except (*CAUGHT, AttributeError):
        return {}


def _verify_qualification_templates(config: RunsItselfConfig, deps: RunsItselfDeps) -> dict:
    if config.qualification_package is None:
        return installed_template_identity(deps.aws, config.stack_name)
    identities = [installed_template_identity(deps.aws, name, config.qualification_package)
                  for name in configured_stacks(config)]
    return identities[0]


def _resolved_watchdog_mode(aws: Any, stack_name: str) -> str | None:
    try:
        param = aws('ssm', 'get-parameter', '--name', f'/honua/{stack_name}/watchdog/mode')
        value = (param.get('Parameter') or {}).get('Value')
    except (*CAUGHT, AttributeError, KeyError, TypeError):
        return None
    return value if value in ('Act', 'NotifyOnly', 'Off') else None


def install_identity(aws: Any, stack_name: str, run_id: str) -> dict:
    """Whether this run installed the stack, and the effective watchdog mode the install carries."""
    stack = aws('cloudformation', 'describe-stacks', '--stack-name', stack_name)['Stacks'][0]
    params = {item.get('ParameterKey'): item.get('ParameterValue') for item in stack.get('Parameters') or []}
    tags = {item.get('Key'): item.get('Value') for item in stack.get('Tags') or []}
    mode = params.get('WatchdogMode')
    if mode == 'Auto':
        mode = _resolved_watchdog_mode(aws, stack_name)
    return {'freshInstall': tags.get('HonuaGateAttempt') == run_id, 'watchdogMode': mode}


def _load_partial(path: Path) -> dict:
    if not path.exists():
        return {}
    rows = json.loads(path.read_text(encoding='utf-8'))
    require(isinstance(rows, dict), 'Partial Runs-Itself rows must be a JSON object')
    return rows


def run_qualification(config: RunsItselfConfig, deps: RunsItselfDeps,
                      rows: tuple[int, ...] = REQUIRED_ROWS) -> dict:
    """Run `rows`, merged with rows an earlier step of this run recorded; write the proof once all have run."""
    validate_config(config)
    require(rows and set(rows) <= set(REQUIRED_ROWS), 'rows must be required Runs-Itself rows')
    require(config.gate_script.is_file(), 'Gate harness script does not exist')
    installs = _verify_candidate_stacks(config, deps)
    template = _verify_qualification_templates(config, deps)
    config.output_dir.mkdir(parents=True, exist_ok=True)
    partial = config.output_dir / PARTIAL_ROWS
    recorded = _load_partial(partial)
    # A later step keeps the one-metric-minute gap after the rows an earlier step ran.
    last_stack_end = {entry['stackName']: dt.datetime.fromisoformat(entry['endedAt'])
                      for entry in recorded.values() if entry.get('endedAt')}
    for row in rows:
        _wait_fresh_metric_minute(target_stack_for_row(config, row), last_stack_end, deps)
        _, entry, ended_at = _execute_row(row, config, deps)
        last_stack_end[entry['stackName']] = ended_at
        recorded[ROW_TO_OPERATES_ID[row]] = entry
        partial.write_text(json.dumps(recorded, indent=2) + '\n', encoding='utf-8')
    rows_payload = {row_id: recorded[row_id] for row_id in OPERATES_IDS if row_id in recorded}
    if tuple(rows_payload) != OPERATES_IDS:
        return {'status': 'PARTIAL', 'rows': rows_payload}
    email_confirmed = _confirmed(deps.email_confirmed)
    tap_confirmed = _confirmed(deps.tap_confirmed)
    fresh = all(item['freshInstall'] for item in installs.values())
    mode = installs[config.stack_name]['watchdogMode']
    # Every row already proves its notices arrived through the tap; the confirmed tap subscription
    # guards against a silently unsubscribed queue. Only a GA proof also needs a person's email click.
    delivery = tap_confirmed and (email_confirmed or config.release_tier != 'ga')
    passed = (delivery and fresh and mode == 'Act'
              and all(entry['status'] == 'PASS' for entry in rows_payload.values()))
    observed_at = deps.utc_now().replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    proof = {
        'serverSha': config.server_sha,
        'imageDigest': config.server_digest,
        'platformLockDigest': config.platform_lock_digest,
        'observedAt': observed_at,
        'stackName': config.stack_name,
        'budgetStackName': config.budget_stack_name,
        'harnessSha': config.harness_sha,
        **template,
        'freshInstall': fresh,
        'watchdogMode': mode,
        'releaseTier': config.release_tier,
        'notificationTapConfirmed': tap_confirmed,
        'emailSubscriptionConfirmed': email_confirmed,
        'status': 'PASS' if passed else 'FAIL',
        'unattendedPersonMinutes': compute_unattended_person_minutes(rows_payload),
        'rows': rows_payload,
    }
    (config.output_dir / 'runs-itself-proof.json').write_text(
        json.dumps(proof, indent=2) + '\n', encoding='utf-8',
    )
    partial.unlink()
    return proof


def _confirmed(check: Callable[[], bool]) -> bool:
    try:
        return check() is True
    except CAUGHT:
        return False


def summary_markdown(proof: dict) -> str:
    """Per-row table for the job summary: status, recovery minutes, delivered messages and the failure."""
    lines = [f"Runs-Itself on {proof['serverSha'][:12]} with installer harness {proof['harnessSha'][:12]}: "
             f"**{proof['status']}**", '',
             f"Notification tap subscription confirmed: {'yes' if proof['notificationTapConfirmed'] else 'no'}; "
             f"operations email confirmed: {'yes' if proof['emailSubscriptionConfirmed'] else 'no'} "
             f"(required for {proof['releaseTier']}: {'yes' if proof['releaseTier'] == 'ga' else 'no'})", '',
             '| Row | Status | Recovery minutes | SNS messages | Failure |', '| --- | --- | --- | --- | --- |']
    for row_id, entry in proof['rows'].items():
        minutes = entry.get('recoveryMinutes')
        failure = redact(str(entry.get('error', ''))).replace('|', '/').replace('\n', ' ')[:200]
        lines.append(f"| {row_id} | {entry['status']} | {'' if minutes is None else minutes} "
                     f"| {len(entry.get('snsMessageIds', []))} | {failure} |")
    return '\n'.join(lines) + '\n'


def _default_run_gate(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, timeout=GATE_TIMEOUT_SECONDS, check=False)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server-sha', required=True)
    parser.add_argument('--server-digest', required=True)
    parser.add_argument('--platform-lock-digest', required=True)
    parser.add_argument('--stacks', type=Path, required=True,
                        help='The install step output: primary, budget and tap stack names and the tap queue')
    parser.add_argument('--harness-sha', required=True)
    parser.add_argument('--gate-script', type=Path, required=True)
    parser.add_argument('--artifacts', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--summary', type=Path)
    parser.add_argument('--rows', default=','.join(map(str, REQUIRED_ROWS)),
                        help='Comma-separated rows for this step; later steps of the same run add the rest')
    parser.add_argument('--region', default=DEFAULT_REGION)
    parser.add_argument('--image-repo', default=DEFAULT_SERVER_IMAGE_REPO)
    parser.add_argument('--release-tier', choices=RELEASE_TIERS, default='rc',
                        help='ga also requires the confirmed operations email (the manual spot-check)')
    parser.add_argument('--qualification-package', type=Path,
                        help='Verified qualification package directory from tools/installer_package.py')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        stacks = json.loads(args.stacks.read_text(encoding='utf-8'))
        config = RunsItselfConfig(
            server_sha=args.server_sha, server_digest=args.server_digest,
            platform_lock_digest=args.platform_lock_digest, stack_name=stacks['primary'],
            budget_stack_name=stacks['budget'], tap_queue_url=stacks['tapQueueUrl'],
            harness_sha=args.harness_sha, run_id=str(stacks['runId']), gate_script=args.gate_script,
            artifacts_dir=args.artifacts, output_dir=args.out, region=args.region,
            image_repo=args.image_repo, release_tier=args.release_tier,
            qualification_package=args.qualification_package,
        )
        aws = make_aws_client(config.region)
        deps = RunsItselfDeps(
            aws=aws, inspect_image=inspect_ghcr_image, run_gate=_default_run_gate,
            verify_notifications=verify_row_notifications,
            utc_now=lambda: dt.datetime.now(dt.timezone.utc),
            read_tap=lambda sink: drain_tap(aws, config.tap_queue_url, sink),
            email_confirmed=lambda: email_subscription_confirmed(aws, operations_topic(aws, config.stack_name)),
            tap_confirmed=lambda: tap_subscription_confirmed(
                aws, operations_topic(aws, config.stack_name), config.tap_queue_url),
        )
        rows = tuple(int(item) for item in args.rows.split(','))
        proof = run_qualification(config, deps, rows)
        if args.summary and proof['status'] != 'PARTIAL':
            with args.summary.open('a', encoding='utf-8') as stream:
                stream.write(summary_markdown(proof))
    except (*CAUGHT, json.JSONDecodeError) as error:
        print(f'Runs-Itself qualification failed: {error}', file=sys.stderr)
        return 1
    if proof['status'] == 'PARTIAL':
        failed = [row_id for row_id, entry in proof['rows'].items() if entry['status'] != 'PASS']
        if failed:
            print(f'Runs-Itself rows failed: {", ".join(failed)}', file=sys.stderr)
        return 1 if failed else 0
    if proof['status'] != 'PASS':
        print('Runs-Itself qualification failed: see the per-row results in the proof', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
