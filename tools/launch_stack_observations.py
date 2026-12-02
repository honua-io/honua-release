"""Read-only ECS observations for the authenticated Launch Stack producer.

The caller supplies a region-bound AWS JSON client, credentials and run lifecycle.
These observations do not certify AOT, security controls or candidate provenance.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address
import re

from cfn_template import TemplateContext, TemplateError, parse_template_body

READINESS_ALARM_METRICS = {
    'OpsAlarmNoHealthyTargets': 'HealthyHostCount',
    'OpsAlarmUnhealthyTargets': 'UnHealthyHostCount',
}
VALID_ALARM_STATES = frozenset({'OK', 'INSUFFICIENT_DATA'})
KNOWN_ALARM_STATES = VALID_ALARM_STATES | {'ALARM'}
DIGEST_IMAGE_RE = re.compile(r'[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64}')
SERVER_CONTAINER_PORT = 8080
METRIC_WINDOW_MINUTES = 5
METRIC_PERIOD_SECONDS = 60
ARN_RESOURCE_PART_INDEX = 5
ZERO_UNHEALTHY_TARGETS = 0.0


class ObservationError(ValueError):
    pass


class ReadinessPendingError(ObservationError):
    pass


@dataclass(frozen=True)
class ReadinessContext:
    template: dict
    stack: dict | None = None
    target_group_arn: str = ''
    alarms: dict[str, str] = field(default_factory=dict)


def require(condition, reason):
    if not condition:
        raise ObservationError(reason)


def _require_ready(condition, reason):
    if not condition:
        raise ReadinessPendingError(reason)


def one(values, reason):
    require(isinstance(values, list) and len(values) == 1, reason)
    return values[0]


def stack_state(aws, stack_name, stack_id=None, *, describe=None):
    identity = stack_id or stack_name
    if describe is None:
        response = aws('cloudformation', 'describe-stacks', '--stack-name', identity)
    else:
        response = describe(identity)
    stack = one(response.get('Stacks'), 'Missing or ambiguous stack')
    require(stack.get('StackName') == stack_name and (stack_id is None or stack.get('StackId') == stack_id),
            'Stack identity differs')
    require(stack.get('StackStatus') in ('CREATE_COMPLETE', 'UPDATE_COMPLETE'),
            'Stack has not completed the requested deployment')
    require({'Key': 'HonuaGate', 'Value': 'true'} in stack.get('Tags', []),
            'Stack lacks the required gate tag')
    return stack


def resource_summaries(aws, stack_identity):
    resources = []
    seen_tokens = set()
    page_args = ()
    while True:
        response = aws('cloudformation', 'list-stack-resources', '--stack-name', stack_identity, *page_args)
        page = response.get('StackResourceSummaries')
        require(isinstance(page, list), 'Incomplete stack resource response')
        resources.extend(page)
        token = response.get('NextToken')
        if token is None:
            return resources
        require(isinstance(token, str) and token and token not in seen_tokens,
                'Incomplete stack resource response: invalid continuation')
        seen_tokens.add(token)
        page_args = ('--next-token', token)


def extract_stack_resources(summaries):
    resources = {}
    for logical, kind in (('Cluster', 'AWS::ECS::Cluster'), ('Service', 'AWS::ECS::Service'),
                          ('ServerTask', 'AWS::ECS::TaskDefinition'),
                          ('Targets', 'AWS::ElasticLoadBalancingV2::TargetGroup')):
        resource = one([r for r in summaries
                        if r.get('LogicalResourceId') == logical], f'Missing stack resource {logical}')
        require(resource.get('ResourceType') == kind and resource.get('PhysicalResourceId'),
                f'Invalid stack resource {logical}')
        resources[logical] = resource['PhysicalResourceId']
    return resources


def stack_resources(aws, stack_name):
    return extract_stack_resources(resource_summaries(aws, stack_name))


def readiness_alarm_names(summaries):
    alarms = {}
    for logical in READINESS_ALARM_METRICS:
        alarm = one([r for r in summaries if r.get('LogicalResourceId') == logical],
                    f'Missing readiness alarm resource {logical}')
        require(alarm.get('ResourceType') == 'AWS::CloudWatch::Alarm' and alarm.get('PhysicalResourceId'),
                f'Invalid readiness alarm resource {logical}')
        alarms[logical] = alarm['PhysicalResourceId']
    return alarms


def stack_template(aws, stack_identity):
    response = aws('cloudformation', 'get-template', '--stack-name', stack_identity)
    body = response.get('TemplateBody') if isinstance(response, dict) else None
    try:
        return parse_template_body(body, 'Invalid stack template')
    except TemplateError as error:
        raise ObservationError(str(error)) from None


def service_state(aws, resources):
    response = aws('ecs', 'describe-services', '--cluster', resources['Cluster'],
                   '--services', resources['Service'])
    require(not response.get('failures'), 'ECS service lookup failed')
    service = one(response.get('services'), 'Missing or ambiguous ECS service')
    require(resources['Service'] in (service.get('serviceArn'), service.get('serviceName')),
            'ECS service identity differs')
    require(service.get('status') == 'ACTIVE' and service.get('launchType') == 'FARGATE',
            'Service is not active Fargate')
    desired = service.get('desiredCount')
    require(type(desired) is int and desired > 0 and service.get('runningCount') == desired
            and service.get('pendingCount') == 0, 'Service has not converged')
    require(service.get('taskDefinition') == resources['ServerTask'], 'Service uses another task revision')
    require({'targetGroupArn': resources['Targets'], 'containerName': 'honua', 'containerPort': 8080}
            in service.get('loadBalancers', []), 'Service is not bound to the stack readiness target group')
    deployment = one(service.get('deployments'), 'Service has mixed deployments')
    require(deployment.get('status') == 'PRIMARY' and deployment.get('rolloutState') == 'COMPLETED'
            and deployment.get('taskDefinition') == resources['ServerTask'], 'Deployment is incomplete')
    return service


def resolved_properties(ctx, logical_id, expected_type):
    try:
        return ctx.resolved_properties(logical_id, expected_type)
    except TemplateError as error:
        raise ObservationError(str(error)) from None


def _resolved_resource_properties(template, stack, resource_spec):
    logical_id, expected_type = resource_spec
    return resolved_properties(TemplateContext(template, stack), logical_id, expected_type)


def task_definition(template, stack=None):
    props = _resolved_resource_properties(template, stack, ('ServerTask', 'AWS::ECS::TaskDefinition'))
    compatibilities = props.get('RequiresCompatibilities')
    require(isinstance(compatibilities, list) and 'FARGATE' in compatibilities
            and props.get('NetworkMode') == 'awsvpc', 'Task definition is not active Fargate')
    platform = props.get('RuntimePlatform')
    require(isinstance(platform, dict) and platform.get('CpuArchitecture') in ('ARM64', 'X86_64')
            and platform.get('OperatingSystemFamily') == 'LINUX', 'Missing Linux platform identity')
    container = server_container(props.get('ContainerDefinitions', []))
    image = container.get('Image', '')
    require(container.get('Essential') is True
            and isinstance(image, str) and DIGEST_IMAGE_RE.fullmatch(image),
            'Gate server image must be digest pinned')
    return {'declaredImage': image, 'cpuArchitecture': platform['CpuArchitecture']}


def running_tasks(aws, resources):
    response = aws('ecs', 'list-tasks', '--cluster', resources['Cluster'],
                   '--service-name', resources['Service'], '--desired-status', 'RUNNING')
    require(not response.get('nextToken') and not response.get('NextToken'),
            'Incomplete task list response')
    arns = response.get('taskArns', [])
    require(arns and len(set(arns)) == len(arns), 'Missing or duplicate running task identities')
    tasks = []
    for offset in range(0, len(arns), 100):
        batch = arns[offset:offset + 100]
        response = aws('ecs', 'describe-tasks', '--cluster', resources['Cluster'], '--tasks', *batch)
        require(not response.get('failures'), 'ECS task lookup failed')
        observed = response.get('tasks', [])
        identities = [task.get('taskArn') for task in observed]
        require(len(identities) == len(batch) and set(identities) == set(batch),
                'Incomplete or duplicate task observations')
        tasks.extend(observed)
    return tasks


def server_container(containers):
    require(isinstance(containers, list), 'Missing or ambiguous server container')
    matches = [
        container for container in containers
        if isinstance(container, dict) and (container.get('name') == 'honua' or container.get('Name') == 'honua')
    ]
    return one(matches, 'Missing or ambiguous server container')


def server_digest(task, resources):
    require(task.get('taskDefinitionArn') == resources['ServerTask'], 'Running task uses another revision')
    require(task.get('launchType') == 'FARGATE' and task.get('lastStatus') == 'RUNNING'
            and task.get('desiredStatus') == 'RUNNING' and task.get('healthStatus') != 'UNHEALTHY',
            'Running task is not healthy Fargate')
    container = server_container(task.get('containers', []))
    require(container.get('lastStatus') == 'RUNNING' and container.get('healthStatus') != 'UNHEALTHY',
            'Running server container is not healthy')
    digest = container.get('imageDigest', '')
    require(re.fullmatch(r'sha256:[0-9a-f]{64}', digest), 'Missing observed server image digest')
    return digest


def task_snapshot(tasks, resources):
    observations = {}
    for task in tasks:
        digest = server_digest(task, resources)
        container = server_container(task.get('containers', []))
        observations[task['taskArn']] = {
            'digest': digest, 'health': task.get('healthStatus'),
            'containerHealth': container.get('healthStatus'),
            'network': container.get('networkInterfaces'),
        }
    return observations


def readiness_group(template, stack=None):
    props = _resolved_resource_properties(
        template, stack, ('Targets', 'AWS::ElasticLoadBalancingV2::TargetGroup'),
    )
    port = props.get('Port')
    require(props.get('TargetType') == 'ip' and type(port) is int and port == SERVER_CONTAINER_PORT
            and props.get('Protocol') == 'HTTP', 'Readiness target group identity differs')
    matcher = props.get('Matcher')
    protocol = props.get('HealthCheckProtocol', 'HTTP')
    hc_port = props.get('HealthCheckPort', 'traffic-port')
    require(props.get('HealthCheckEnabled', True) is True
            and props.get('HealthCheckPath') == '/healthz/ready'
            and protocol == 'HTTP' and hc_port == 'traffic-port'
            and isinstance(matcher, dict) and matcher.get('HttpCode') == '200',
            'Readiness health check differs')


def _verify_task_addresses(tasks):
    addresses = []
    for task in tasks:
        container = server_container(task.get('containers', []))
        interface = one(container.get('networkInterfaces'), 'Missing server network interface')
        try:
            addresses.append(str(IPv4Address(interface.get('privateIpv4Address', ''))))
        except ValueError:
            raise ObservationError('Invalid server network address') from None
    require(len(set(addresses)) == len(tasks), 'Duplicate server network identities')


def _alarm_dimensions(alarm, expected_metric, target_group_dim):
    require(alarm.get('Namespace') == 'AWS/ApplicationELB'
            and alarm.get('MetricName') == expected_metric,
            'Readiness alarm metric definition differs')
    raw_dims = alarm.get('Dimensions')
    require(isinstance(raw_dims, list), 'Missing readiness alarm dimensions')
    dims = {item.get('Name'): item.get('Value') for item in raw_dims if isinstance(item, dict)}
    lb_name = dims.get('LoadBalancer')
    require(dims.get('TargetGroup') == target_group_dim
            and isinstance(lb_name, str) and bool(lb_name),
            'Readiness alarm dimensions do not match stack target group')
    return (f'Name=LoadBalancer,Value={lb_name}', f'Name=TargetGroup,Value={target_group_dim}')


def _metric_number(point, key):
    value = point.get(key)
    require(isinstance(value, (int, float)) and not isinstance(value, bool),
            f'Malformed readiness telemetry value for {key}')
    return float(value)


def _parse_utc_timestamp(raw, reason):
    require(isinstance(raw, str) and bool(raw), reason)
    try:
        stamp = datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        raise ObservationError(reason) from None
    require(stamp.tzinfo is not None, reason)
    return stamp


def _latest_task_start(tasks):
    return max(
        _parse_utc_timestamp(task.get('startedAt'), 'Missing running task start timestamp')
        for task in tasks
    )


def _metric_timestamp(point):
    return _parse_utc_timestamp(point.get('Timestamp'), 'Malformed readiness telemetry timestamp')


def _latest_metric_point(aws, metric_name, dim_args):
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = end - timedelta(minutes=METRIC_WINDOW_MINUTES)
    response = aws(
        'cloudwatch', 'get-metric-statistics',
        '--namespace', 'AWS/ApplicationELB',
        '--metric-name', metric_name,
        '--dimensions', *dim_args,
        '--start-time', start.isoformat().replace('+00:00', 'Z'),
        '--end-time', end.isoformat().replace('+00:00', 'Z'),
        '--period', str(METRIC_PERIOD_SECONDS),
        '--statistics', 'Minimum', 'Maximum',
    )
    points = response.get('Datapoints')
    require(points is None or isinstance(points, list), f'Malformed readiness telemetry for {metric_name}')
    _require_ready(isinstance(points, list) and bool(points), f'Missing readiness telemetry for {metric_name}')
    require(all(isinstance(point, dict) for point in points), f'Malformed readiness telemetry for {metric_name}')
    return max(points, key=_metric_timestamp)


def _check_readiness_metric(aws, metric_name, expected):
    dim_args, task_count, min_timestamp = expected
    point = _latest_metric_point(aws, metric_name, dim_args)
    _require_ready(_metric_timestamp(point) >= min_timestamp,
                   'Readiness telemetry predates the current running tasks')
    if metric_name == 'HealthyHostCount':
        _require_ready(_metric_number(point, 'Minimum') == task_count
                       and _metric_number(point, 'Maximum') == task_count,
                       'Readiness healthy target count does not match running tasks')
        return
    _require_ready(_metric_number(point, 'Maximum') == ZERO_UNHEALTHY_TARGETS,
                   'Readiness telemetry reports unhealthy targets')


def _verify_readiness_telemetry(aws, tasks, readiness):
    require(set(readiness.alarms) == set(READINESS_ALARM_METRICS)
            and all(isinstance(name, str) and name for name in readiness.alarms.values()),
            'Missing required readiness alarm bindings')
    min_timestamp = _latest_task_start(tasks)
    alarm_names = tuple(readiness.alarms[logical] for logical in READINESS_ALARM_METRICS)
    response = aws('cloudwatch', 'describe-alarms', '--alarm-names', *alarm_names, '--alarm-types', 'MetricAlarm')
    alarms = response.get('MetricAlarms')
    require(isinstance(alarms, list) and len(alarms) == len(alarm_names),
            'Incomplete readiness alarm response')
    by_name = {alarm.get('AlarmName'): alarm for alarm in alarms if isinstance(alarm, dict)}
    require(set(by_name) == set(alarm_names), 'Readiness alarm response identity differs')
    target_group_dim = readiness.target_group_arn.split(':', ARN_RESOURCE_PART_INDEX)[-1]
    require(bool(target_group_dim), 'Missing readiness target group identity')
    checked = []
    for logical, metric_name in READINESS_ALARM_METRICS.items():
        alarm = by_name[readiness.alarms[logical]]
        require(alarm.get('StateValue') in KNOWN_ALARM_STATES, 'Readiness target alarm state is invalid')
        checked.append((alarm, metric_name, _alarm_dimensions(alarm, metric_name, target_group_dim)))
    for alarm, metric_name, dim_args in checked:
        _require_ready(alarm.get('StateValue') != 'ALARM', 'Readiness target alarm is in ALARM state')
        _check_readiness_metric(aws, metric_name, (dim_args, float(len(tasks)), min_timestamp))


def ready_targets(aws, tasks, readiness):
    readiness_group(readiness.template, readiness.stack)
    _verify_task_addresses(tasks)
    _verify_readiness_telemetry(aws, tasks, readiness)
    readiness_group(readiness.template, readiness.stack)


def observe_stack(aws, stack_name, *, stack_id=None, describe=None):
    require(isinstance(stack_name, str) and re.fullmatch(r'honua-gate-[a-zA-Z0-9-]+', stack_name),
            'Only disposable gate stacks may be observed')
    started = datetime.now(timezone.utc).isoformat()
    identity = stack_id or stack_name
    stack = stack_state(aws, stack_name, stack_id, describe=describe)
    summaries = resource_summaries(aws, identity)
    resources = extract_stack_resources(summaries)
    template = stack_template(aws, identity)
    service = service_state(aws, resources)
    definition = task_definition(template, stack)
    tasks = running_tasks(aws, resources)
    require(len(tasks) == service['desiredCount'], 'Running task count differs from desired capacity')
    snapshot = task_snapshot(tasks, resources)
    digests = {task['digest'] for task in snapshot.values()}
    require(len(digests) == 1, 'Running tasks have mixed image digests')
    readiness = ReadinessContext(template, stack, resources['Targets'], readiness_alarm_names(summaries))
    ready_targets(aws, tasks, readiness)
    require(task_snapshot(running_tasks(aws, resources), resources) == snapshot,
            'Tasks changed during readiness observation')
    require(service_state(aws, resources) == service, 'Service changed during observation')
    require(stack_state(aws, stack_name, stack_id, describe=describe) == stack, 'Stack changed during observation')
    require(stack_template(aws, identity) == template, 'Stack template changed during observation')
    return {'stackName': stack_name, 'startedAt': started,
            'completedAt': datetime.now(timezone.utc).isoformat(), **definition,
            'observedPlatformImageDigest': digests.pop(), 'healthyTaskCount': len(tasks)}
