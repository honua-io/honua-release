"""Lifecycle core for a disposable native ECS qualification stack."""
from datetime import datetime, timezone

import yaml

from image_platforms import DIGEST_RE, image_platform_digests
from launch_stack_observations import ObservationError, observe_stack, one, require, resource_summaries

from native_ecs_attempt import AmbiguousStackCreate, describe_with_retry, open_attempt

RETAINED_DELETION_POLICIES = frozenset({'Retain', 'RetainExceptOnCreate'})


class _CfnTemplateLoader(yaml.SafeLoader):
    pass


def _construct_cfn_tag(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {tag_suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {tag_suffix: loader.construct_sequence(node)}
    if isinstance(node, yaml.MappingNode):
        return {tag_suffix: loader.construct_mapping(node)}
    return None


_CfnTemplateLoader.add_multi_constructor('!', _construct_cfn_tag)


def resource_identities(resources):
    return {(resource['LogicalResourceId'], resource.get('PhysicalResourceId')) for resource in resources}


def _parse_template_body(body):
    if isinstance(body, dict):
        return body
    require(isinstance(body, str) and bool(body.strip()),
            'Stack resource deletion was not confirmed: missing stack template')
    try:
        return yaml.load(body, Loader=_CfnTemplateLoader)
    except yaml.YAMLError:
        raise ObservationError('Stack resource deletion was not confirmed: invalid stack template') from None


def _template_retained_ids(aws, stack_id):
    response = aws('cloudformation', 'get-template', '--stack-name', stack_id)
    body = response.get('TemplateBody') if isinstance(response, dict) else None
    document = _parse_template_body(body)
    require(isinstance(document, dict), 'Stack resource deletion was not confirmed: invalid stack template')
    resources = document.get('Resources')
    require(isinstance(resources, dict), 'Stack resource deletion was not confirmed: missing template Resources')
    return {
        logical_id for logical_id, definition in resources.items()
        if isinstance(logical_id, str)
        and isinstance(definition, dict)
        and definition.get('DeletionPolicy') in RETAINED_DELETION_POLICIES
    }


def _verify_resource_deletions(aws, stack_id, resources):
    skipped = []
    for resource in resources:
        status = resource.get('ResourceStatus')
        if status == 'DELETE_COMPLETE':
            continue
        require(status == 'DELETE_SKIPPED', 'Stack resource deletion was not confirmed')
        skipped.append(resource.get('LogicalResourceId'))
    if not skipped:
        return
    retained = _template_retained_ids(aws, stack_id)
    require(all(logical_id in retained for logical_id in skipped),
            'Stack resource deletion was not confirmed')


def cleanup_stack(aws, owned, stack):
    stack_id = stack['StackId']
    status = stack['StackStatus']
    stack_arg = ('--stack-name', stack_id)
    deleting = status in ('DELETE_IN_PROGRESS', 'DELETE_COMPLETE')
    if not deleting:
        prepare = getattr(aws, 'prepare_delete', None)
        if prepare is not None:
            prepare(stack_id)
    known = owned.deletion_inventory(
        stack_id, lambda: resource_identities(resource_summaries(aws, stack_id)),
        already_deleting=deleting,
    )
    if not deleting:
        aws('cloudformation', 'delete-stack', *stack_arg)
    if status != 'DELETE_COMPLETE':
        aws('cloudformation', 'wait', 'stack-delete-complete', *stack_arg)
    response = describe_with_retry(aws, stack_id)
    stack = one(response.get('Stacks'), 'Missing or ambiguous deleted stack')
    require(stack.get('StackId') == stack_id and stack.get('StackStatus') == 'DELETE_COMPLETE',
            'Stack deletion was not confirmed')
    resources = resource_summaries(aws, stack_id)
    require(known <= resource_identities(resources), 'Incomplete resource deletion inventory')
    _verify_resource_deletions(aws, stack_id, resources)
    return {'stackId': stack_id, 'stackStatus': 'DELETE_COMPLETE', 'remainingResources': [],
            'observedAt': datetime.now(timezone.utc).isoformat()}


def verify_installation(installation, image, platform_digests):
    require(installation['declaredImage'] == image, 'Installed image differs from candidate image')
    architecture = {'X86_64': 'amd64', 'ARM64': 'arm64'}.get(installation['cpuArchitecture'])
    expected = platform_digests.get(architecture)
    require(expected is not None and installation['observedPlatformImageDigest'] == expected,
            'Running platform digest differs from candidate pin')
    return {**installation, 'resolvedPlatformImageDigest': expected}


def qualify_installation(aws, candidate, *, attempt, run_journey):
    """Create an owned Redis-off stack and return its installation and deletion evidence.

    The creator uses the owned attempt's name, tags and token (as the CreateStack
    client request token), plus the approved template, parameters and gate tag.
    The AWS adapter owns creation, reads and deletion using one session and
    region. Its scope() returns the verified caller account and effective region. The attempt
    journal must survive runner replay.
    Replay performs cleanup only, because it cannot attest a complete fresh journey.
    """
    image = candidate.get('serverImage')
    index_digest = candidate.get('imageDigest')
    require(isinstance(index_digest, str) and DIGEST_RE.fullmatch(index_digest)
            and isinstance(image, str) and image.count('@') == 1
            and bool(image.split('@')[0]) and image.endswith(f'@{index_digest}'),
            'Invalid candidate image pin')
    platform_digests = image_platform_digests(candidate.get('platformDigests'), index_digest=index_digest)
    require(aws.scope() == (attempt.account, attempt.region),
            'AWS adapter effective account or region differs from the admitted attempt')
    with open_attempt(attempt, image) as owned:
        stack_id = owned.retained_arn()
        if owned.replay:
            cleanup_stack(aws, owned, owned.observe(aws, stack_id=stack_id))
            raise ObservationError('Recovered interrupted attempt and verified cleanup')
        owned.begin_create()
        try:
            stack_id = aws.create_stack(owned, image)
        except (AmbiguousStackCreate, TimeoutError, ConnectionError):
            stack_id = owned.observe(aws)['StackId']
        else:
            owned.observe(aws, stack_id=stack_id)
        try:
            aws('cloudformation', 'wait', 'stack-create-complete', '--stack-name', stack_id)
            observation = observe_stack(
                aws, owned.stack_name, stack_id=stack_id,
                describe=lambda identity: describe_with_retry(aws, identity),
            )
            installation = verify_installation(observation, image, platform_digests)
            run_journey(stack_id)
        finally:
            cleanup = cleanup_stack(aws, owned, owned.observe(aws, stack_id=stack_id))
    return {'stackId': stack_id, 'installedAt': installation['completedAt'],
            'installation': installation, 'cleanup': cleanup}
