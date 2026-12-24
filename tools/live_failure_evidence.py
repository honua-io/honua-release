"""What the install said about itself, read before teardown deletes the logs that say it."""
from __future__ import annotations

from collections.abc import Callable
from functools import partial
import json
from pathlib import Path
from typing import Any

from gate_stack_evidence import redacted
from launch_stack_aws import AwsCommandError
from live_failure_suite.case_evidence import CASES_DIRECTORY
from live_failure_suite.gate_stack import stack_resources, stopped_tasks
from live_failure_suite.models import INSTALL_LOGICAL_ID
from live_failure_suite.server_log import LOG_GROUP_RESOURCE, ServerLog
from native_ecs_attempt import RetryableStackRead

RECENT_STREAMS = 5
LINES_PER_STREAM = 1000
SERVICE_FACTS = ('status', 'desiredCount', 'runningCount', 'pendingCount', 'events')
DEPLOYMENT_FACTS = ('status', 'desiredCount', 'runningCount', 'pendingCount', 'failedTasks', 'createdAt', 'updatedAt',
                    'rolloutState', 'rolloutStateReason')
TASK_FACTS = ('lastStatus', 'stopCode', 'stoppedReason', 'createdAt', 'startedAt', 'stoppedAt', 'healthStatus')
CONTAINER_FACTS = ('name', 'lastStatus', 'exitCode', 'reason', 'healthStatus')


def _picked(item: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    return {name: item[name] for name in names if name in item}


def service_state(aws: Any, resources: dict[str, str]) -> list[dict[str, Any]]:
    found = aws('ecs', 'describe-services', '--cluster', resources['Cluster'], '--services', resources['Service'])
    return [{**_picked(service, SERVICE_FACTS),
             'deployments': [_picked(item, DEPLOYMENT_FACTS) for item in service.get('deployments') or []]}
            for service in found.get('services') or []]


def stopped_task_facts(aws: Any, resources: dict[str, str]) -> list[dict[str, Any]]:
    return [{**_picked(task, TASK_FACTS), 'containers': [_picked(item, CONTAINER_FACTS) for item in task['containers']]}
            for task in stopped_tasks(aws, resources['Cluster'])]


def application_log(aws: Any, resources: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """The last lines of the streams written to most recently, by stream."""
    group = resources['ApplicationLogs']
    streams = aws('logs', 'describe-log-streams', '--log-group-name', group, '--order-by', 'LastEventTime',
                  '--descending', '--max-items', str(RECENT_STREAMS)).get('logStreams') or []
    return {stream['logStreamName']: [
        {'at': event['timestamp'], 'line': event['message']}
        for event in aws('logs', 'get-log-events', '--log-group-name', group, '--log-stream-name',
                         stream['logStreamName'], '--limit', str(LINES_PER_STREAM)).get('events') or []]
            for stream in streams}


def case_log(aws: Any, resources: dict[str, str], case: Path) -> dict[str, Any]:
    """The log of one case's own time window, unless the suite could read it itself."""
    record = json.loads(case.read_text(encoding='utf-8'))
    if isinstance(record['sources'].get('log'), list):
        return {'keptIn': case.name}
    requests = [request['correlationId'] for request in record['requests']]
    log = ServerLog(aws, resources[LOG_GROUP_RESOURCE])
    return {'window': record['window'], 'lines': log.case_lines(tuple(record['window']), requests)}


def _or_reason(read: Callable[[], Any]) -> Any:
    """One part's facts, or why they are missing, so that a refused read does not cost the other parts."""
    try:
        return redacted(read())
    except (AwsCommandError, RetryableStackRead, RuntimeError, OSError, KeyError, ValueError) as error:
        return {'notCollected': redacted(f'{type(error).__name__}: {error}')}


def collect(aws: Any, stack_id: str, out: Path) -> None:
    """Keep the evidence of the install a test stack wraps."""
    collect_install(aws, lambda: stack_resources(aws, stack_id)[INSTALL_LOGICAL_ID], out)


def collect_install(aws: Any, find_install: Callable[[], str], out: Path) -> None:
    """Write each part as soon as it is read: the job may end before the last one is."""
    out.mkdir(parents=True, exist_ok=True)
    resources: dict[str, str] = {}

    def discover() -> list[str]:
        resources.update(stack_resources(aws, find_install()))
        return sorted(resources)

    parts = {'install-resources': discover, 'service': partial(service_state, aws, resources),
             'stopped-tasks': partial(stopped_task_facts, aws, resources),
             'application-log': partial(application_log, aws, resources),
             **{f'log-{case.stem}': partial(case_log, aws, resources, case)
                for case in sorted((out.parent / CASES_DIRECTORY).glob('*.json'))}}
    for name, read in parts.items():
        (out / f'{name}.json').write_text(json.dumps(_or_reason(read), indent=2) + '\n', encoding='utf-8')
