"""AWS candidate binding and notification checks for Runs-Itself qualification."""
from __future__ import annotations

import base64
import datetime as dt
import json
import re
from typing import Any
import zlib

from launch_stack_aws import AwsJsonTransport
from launch_stack_observations import (
    ObservationError, one, require, resource_summaries, running_tasks, service_state,
    stack_resources as ecs_stack_resources, stack_template, task_definition, task_snapshot,
)

AWS_CMD_TIMEOUT_SECONDS = 300
METRIC_PADDING_SECONDS = 60
METRIC_PERIOD_SECONDS = 60
ECS_ARCH_TO_OCI = {'X86_64': 'amd64', 'ARM64': 'arm64'}
UNCONFIRMED_SUBSCRIPTION_STATES = frozenset({'', 'PendingConfirmation', 'Deleted'})


class MetricPendingError(ObservationError):
    """Transient CloudWatch notification metric lag eligible for bounded retry."""


def make_aws_client(region: str) -> AwsJsonTransport:
    return AwsJsonTransport(region, timeout=AWS_CMD_TIMEOUT_SECONDS)


def stack_resources(aws: Any, stack_name: str) -> dict[str, str]:
    summaries = resource_summaries(aws, stack_name)
    return {
        item['LogicalResourceId']: item['PhysicalResourceId']
        for item in summaries
        if item.get('LogicalResourceId') and item.get('PhysicalResourceId')
    }


def verify_stack_candidate_binding(aws: Any, stack_name: str, candidate: dict) -> dict:
    stacks = aws('cloudformation', 'describe-stacks', '--stack-name', stack_name).get('Stacks', [])
    stack = one(stacks, f'Cannot identify gate stack {stack_name}')
    ecs_res = ecs_stack_resources(aws, stack_name)
    service = service_state(aws, ecs_res)
    template = stack_template(aws, stack_name)
    definition = task_definition(template, stack)
    expected_digest = candidate['server_digest']
    require(definition['declaredImage'].endswith('@' + expected_digest),
            f'Stack {stack_name} task definition image does not match candidate server_digest')
    arch = ECS_ARCH_TO_OCI.get(definition['cpuArchitecture'])
    expected_platform = candidate['platform_digests'].get(arch)
    require(bool(expected_platform), f'Candidate lacks verified digest for stack {stack_name} architecture')
    tasks = running_tasks(aws, ecs_res)
    require(len(tasks) == service['desiredCount'],
            f'Stack {stack_name} running task count differs from desired capacity')
    digests = {item['digest'] for item in task_snapshot(tasks, ecs_res).values()}
    require(len(digests) == 1 and next(iter(digests)) in (expected_platform, expected_digest),
            f'Stack {stack_name} running tasks do not match candidate platform digest')
    return {'stackName': stack_name, 'cpuArchitecture': definition['cpuArchitecture'],
            'resolvedPlatformImageDigest': expected_platform}


def decode_watchdog_state(raw: str) -> dict:
    value = json.loads(raw)
    if isinstance(value, dict) and 'zlib_v1' in value:
        packed = base64.b64decode(value['zlib_v1'], validate=True)
        decoder = zlib.decompressobj()
        try:
            decoded = decoder.decompress(packed, 64001)
        except zlib.error as error:
            raise ObservationError(f'Corrupt watchdog state parameter: {error}') from error
        require(len(decoded) <= 64000 and decoder.eof and not decoder.unused_data,
                'Invalid or oversized watchdog state parameter')
        value = json.loads(decoded)
    require(isinstance(value, dict) and isinstance(value.get('outbox'), list),
            'Watchdog state parameter must contain a readable outbox list')
    return value


def _metric_sum(aws: Any, spec: dict, window: tuple[dt.datetime, dt.datetime]) -> float:
    start, end = window
    query_start = start.replace(microsecond=0)
    query_end = (end + dt.timedelta(seconds=METRIC_PADDING_SECONDS)).replace(microsecond=0)
    response = aws(
        'cloudwatch', 'get-metric-statistics',
        '--namespace', spec['namespace'],
        '--metric-name', spec['metric'],
        '--dimensions', f"Name={spec['dim_name']},Value={spec['dim_value']}",
        '--start-time', query_start.isoformat().replace('+00:00', 'Z'),
        '--end-time', query_end.isoformat().replace('+00:00', 'Z'),
        '--period', str(METRIC_PERIOD_SECONDS),
        '--statistics', 'Sum',
    )
    return float(sum(float(point.get('Sum', 0.0)) for point in response.get('Datapoints', [])))


def email_subscription_confirmed(aws: Any, topic_arn: str) -> bool:
    """The install's operations email: SNS holds it pending until the recipient confirms it."""
    subs = aws('sns', 'list-subscriptions-by-topic', '--topic-arn', topic_arn).get('Subscriptions', [])
    emails = [item for item in subs if item.get('Protocol') == 'email']
    return bool(emails) and all(
        str(item.get('SubscriptionArn') or '') not in UNCONFIRMED_SUBSCRIPTION_STATES for item in emails)


def tap_subscription_confirmed(aws: Any, topic_arn: str, queue_url: str) -> bool:
    """The harness-owned SQS subscription on the operations topic: SNS confirms it with no person."""
    match = re.fullmatch(r'https://sqs\.([a-z0-9-]+)\.amazonaws\.com/([0-9]{12})/([A-Za-z0-9_-]+)', queue_url)
    if not match:
        return False
    region, account, name = match.groups()
    queue_arn = f'arn:aws:sqs:{region}:{account}:{name}'
    subs = aws('sns', 'list-subscriptions-by-topic', '--topic-arn', topic_arn).get('Subscriptions', [])
    taps = [item for item in subs if item.get('Protocol') == 'sqs' and item.get('Endpoint') == queue_arn]
    return bool(taps) and all(
        str(item.get('SubscriptionArn') or '') not in UNCONFIRMED_SUBSCRIPTION_STATES for item in taps)


def _sns_failures(aws: Any, topic_arn: str, window: tuple[dt.datetime, dt.datetime]) -> None:
    topic_name = topic_arn.rsplit(':', 1)[-1]
    failed = _metric_sum(
        aws, {'namespace': 'AWS/SNS', 'metric': 'NumberOfNotificationsFailed',
              'dim_name': 'TopicName', 'dim_value': topic_name}, window,
    )
    require(failed == 0.0, 'SNS reported failed notification delivery during fault window')


def tap_notice(envelope: dict) -> dict:
    """One delivered OpsTopic message: SNS message id, topic name, time and, for watchdog notices, incident and stage."""
    require(envelope.get('Type') == 'Notification' and isinstance(envelope.get('MessageId'), str),
            'Notification tap received a message that is not an SNS notification')
    notice = {'messageId': envelope['MessageId'], 'topic': str(envelope.get('TopicArn', '')).rsplit(':', 1)[-1],
              'timestamp': str(envelope.get('Timestamp', ''))}
    try:
        message = json.loads(envelope.get('Message') or '')
    except ValueError:
        return notice
    if isinstance(message, dict) and isinstance(message.get('detail'), dict):
        detail = message['detail']
        notice.update(incidentId=detail.get('incidentId'), stage=detail.get('stage'))
    elif isinstance(message, dict) and message.get('AlarmName'):
        notice.update(alarm=message['AlarmName'], state=message.get('NewStateValue'))
    return notice


def drain_tap(aws: Any, queue_url: str, sink: list[dict]) -> None:
    """Move every message waiting in the harness-owned tap into `sink`; messages that are not notices are dropped."""
    while True:
        batch = aws('sqs', 'receive-message', '--queue-url', queue_url, '--max-number-of-messages', '10',
                    '--wait-time-seconds', '2', '--visibility-timeout', '60').get('Messages', [])
        if not batch:
            return
        for message in batch:
            try:
                sink.append(tap_notice(json.loads(message['Body'])))
            except (ObservationError, ValueError, TypeError):
                pass
            aws('sqs', 'delete-message', '--queue-url', queue_url, '--receipt-handle', message['ReceiptHandle'])


def notices_in_window(notices: list[dict], stack_name: str, window: tuple[dt.datetime, dt.datetime]) -> list[dict]:
    start, end = window
    latest = end + dt.timedelta(seconds=METRIC_PADDING_SECONDS)
    topic = f'{stack_name}-operations'
    return [item for item in notices if item['topic'] == topic and item['timestamp']
            and start <= dt.datetime.fromisoformat(item['timestamp'].replace('Z', '+00:00')) <= latest]


def verify_inbox_clean(aws: Any, stack_name: str) -> None:
    """Every ops-inbox message was sent, and the server has taken it off the queue.

    The watchdog drops an incident notice from its outbox only after both OpsTopic and OpsEvents took it, so
    an empty outbox read after that notice reached the topic shows that OpsEvents took the notice too.
    """
    resources = _notification_resources(aws, stack_name)
    _require_outbox_empty(aws, resources)
    if _message_count(aws, resources['OpsEvents']):
        raise MetricPendingError('The server has not taken every message off OpsEvents')
    # Read last: a message the server keeps failing leaves OpsEvents for the dead-letter queue.
    _require_no_dead_letters(aws, resources)


def _message_count(aws: Any, queue_url: str) -> int:
    """Messages on the queue, whether waiting, delayed or received but not yet deleted."""
    names = [f'ApproximateNumberOfMessages{state}' for state in ('', 'NotVisible', 'Delayed')]
    attrs = aws('sqs', 'get-queue-attributes', '--queue-url', queue_url,
                '--attribute-names', *names).get('Attributes', {})
    counts = [str(attrs.get(name)) for name in names]
    require(all(count.isdecimal() for count in counts), 'An ops queue did not report its message counts')
    return sum(int(count) for count in counts)


def _require_no_dead_letters(aws: Any, resources: dict[str, str]) -> None:
    require(_message_count(aws, resources['OpsDeadLetters']) == 0,
            'OpsDeadLetters contains undelivered ops-inbox messages')


def _require_outbox_empty(aws: Any, resources: dict[str, str]) -> None:
    param = aws('ssm', 'get-parameter', '--name', resources['WatchdogState']).get('Parameter', {})
    state = decode_watchdog_state(str(param.get('Value', '')))
    if state['outbox']:
        raise MetricPendingError('Watchdog outbox still has undelivered notices')


def _require_inbox_clean(aws: Any, resources: dict[str, str]) -> None:
    _require_no_dead_letters(aws, resources)
    _require_outbox_empty(aws, resources)


def _verify_inbox_channel(aws: Any, resources: dict[str, str], window: tuple[dt.datetime, dt.datetime]) -> dict:
    """The inbox queue took some event: necessary for this row's event to be there, never proof that it is."""
    _require_inbox_clean(aws, resources)
    queue_name = resources['OpsEvents'].rstrip('/').rsplit('/', 1)[-1]
    sent = _metric_sum(
        aws, {'namespace': 'AWS/SQS', 'metric': 'NumberOfMessagesSent',
              'dim_name': 'QueueName', 'dim_value': queue_name}, window,
    )
    if sent < 1.0:
        raise MetricPendingError('No ops-inbox event queued to OpsEvents during fault window')
    return {'sqsSent': int(sent)}


def _notification_resources(aws: Any, stack_name: str) -> dict[str, str]:
    resources = stack_resources(aws, stack_name)
    for logical in ('OpsTopic', 'OpsEvents', 'OpsDeadLetters', 'WatchdogState'):
        require(logical in resources, f'Missing required stack resource {logical}')
    return resources


def verify_row_notifications(
    aws: Any, stack_name: str, window: tuple[dt.datetime, dt.datetime],
) -> dict:
    """Both notification channels worked during an outage row; neither metric says what they carried."""
    resources = _notification_resources(aws, stack_name)
    _sns_failures(aws, resources['OpsTopic'], window)
    return _verify_inbox_channel(aws, resources, window)


def verify_row_channels_healthy(
    aws: Any, stack_name: str, window: tuple[dt.datetime, dt.datetime],
) -> dict:
    """SNS and inbox health without demanding a page, after sub-alarm recovery."""
    resources = _notification_resources(aws, stack_name)
    _sns_failures(aws, resources['OpsTopic'], window)
    _require_inbox_clean(aws, resources)
    return {'subAlarmRecovery': True}


def operations_topic(aws: Any, stack_name: str) -> str:
    return _notification_resources(aws, stack_name)['OpsTopic']
