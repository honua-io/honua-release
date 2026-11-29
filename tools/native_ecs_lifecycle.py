"""Lifecycle core for a disposable native ECS qualification stack."""
from datetime import datetime, timezone
import json
import re

from image_platforms import DIGEST_RE, image_platform_digests
from launch_stack_observations import ObservationError, observe_stack, one, require, resource_summaries

from native_ecs_attempt import AmbiguousStackCreate, describe_with_retry, open_attempt

RETAINED_DELETION_POLICIES = frozenset({'Retain', 'RetainExceptOnCreate'})
BLOCK_SCALAR_RE = re.compile(r'^(?:!\S+\s+)?[|>](?:[+-][1-9]?|[1-9][+-]?)?$')
YAML_MAPPING_RE = re.compile(r'^(?:"([^"\\]+)"|\'([^\']+)\'|([A-Za-z0-9_.-]+))\s*:(?:\s+(.*)|\s*)$')
YAML_VALUE_OPENERS = frozenset(' \t[{,:')


def resource_identities(resources):
    return {(resource['LogicalResourceId'], resource.get('PhysicalResourceId')) for resource in resources}


def _strip_yaml_comment(raw):
    return re.split(r'(?:^|\s)#', raw.strip(), maxsplit=1)[0].strip()


def _unquote_yaml_scalar(raw):
    text = raw.strip()
    if len(text) >= 2 and text[0] in ('"', "'"):
        end = text.find(text[0], 1)
        if end != -1 and (end == len(text) - 1 or text[end + 1:].lstrip().startswith('#')):
            return text[1:end]
    return _strip_yaml_comment(text)


def _yaml_mapping_entry(stripped):
    match = YAML_MAPPING_RE.match(stripped)
    if not match:
        return None, ''
    return match.group(1) or match.group(2) or match.group(3), match.group(4) or ''


def _starts_block_scalar(stripped):
    if stripped.startswith('- '):
        return bool(BLOCK_SCALAR_RE.fullmatch(_strip_yaml_comment(stripped[2:])))
    key, raw_value = _yaml_mapping_entry(stripped)
    return key is not None and bool(BLOCK_SCALAR_RE.fullmatch(_strip_yaml_comment(raw_value)))


def _advance_quoted(text, idx, quote):
    ch = text[idx]
    if quote == "'":
        if ch == "'" and idx + 1 < len(text) and text[idx + 1] == "'":
            return idx + 2, quote
        return idx + 1, (None if ch == "'" else quote)
    if ch == '\\':
        return idx + 2, quote
    return idx + 1, (None if ch == '"' else quote)


def _scan_yaml_line(text, quote, flow_depth):
    idx = 0
    while idx < len(text):
        if quote is not None:
            idx, quote = _advance_quoted(text, idx, quote)
            continue
        ch = text[idx]
        if ch == '#' and (idx == 0 or text[idx - 1] in ' \t'):
            break
        at_opener = idx == 0 or text[idx - 1] in YAML_VALUE_OPENERS
        if ch in ('"', "'") and at_opener:
            quote = ch
        elif ch in '{[' and (at_opener or flow_depth > 0):
            flow_depth += 1
        elif ch in '}]' and flow_depth > 0:
            flow_depth -= 1
        idx += 1
    return quote, flow_depth


def _iter_yaml_lines(text):
    block_indent = None
    quote, flow_depth = None, 0
    for raw_line in text.lstrip('\ufeff').splitlines():
        if not raw_line.strip():
            continue
        indent = len(raw_line) - len(raw_line.lstrip(' '))
        stripped = raw_line[indent:]
        require(not stripped.startswith('\t'),
                'Stack resource deletion was not confirmed: invalid stack template')
        if quote is not None or flow_depth > 0:
            quote, flow_depth = _scan_yaml_line(stripped, quote, flow_depth)
            continue
        if block_indent is not None and indent > block_indent:
            continue
        block_indent = None
        if stripped.startswith('#'):
            continue
        yield indent, stripped
        quote, flow_depth = _scan_yaml_line(stripped, quote, flow_depth)
        if quote is None and flow_depth == 0 and _starts_block_scalar(stripped):
            block_indent = indent
    require(quote is None and flow_depth == 0,
            'Stack resource deletion was not confirmed: invalid stack template')


def _retained_ids_from_yaml(text):
    found_resources = False
    in_resources = False
    resource_indent = prop_indent = current_resource = None
    retained = set()
    for indent, stripped in _iter_yaml_lines(text):
        key, raw_value = _yaml_mapping_entry(stripped)
        if indent == 0:
            in_resources = key == 'Resources' and not _strip_yaml_comment(raw_value)
            found_resources = found_resources or in_resources
            resource_indent = prop_indent = current_resource = None
            continue
        if not in_resources:
            continue
        if resource_indent is None:
            resource_indent = indent
        if indent == resource_indent:
            current_resource, prop_indent = key, None
            continue
        if current_resource is None or indent < resource_indent:
            continue
        if prop_indent is None:
            prop_indent = indent
        if (indent == prop_indent and key == 'DeletionPolicy'
                and _unquote_yaml_scalar(raw_value) in RETAINED_DELETION_POLICIES):
            retained.add(current_resource)
    require(found_resources, 'Stack resource deletion was not confirmed: missing template Resources')
    return retained


def _retained_ids_from_mapping(document):
    require(isinstance(document, dict), 'Stack resource deletion was not confirmed: invalid stack template')
    resources = document.get('Resources')
    require(isinstance(resources, dict), 'Stack resource deletion was not confirmed: missing template Resources')
    return {
        logical_id for logical_id, definition in resources.items()
        if isinstance(logical_id, str)
        and isinstance(definition, dict)
        and definition.get('DeletionPolicy') in RETAINED_DELETION_POLICIES
    }


def _parse_json_template(text):
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        raise ObservationError('Stack resource deletion was not confirmed: invalid stack template') from None
    return _retained_ids_from_mapping(parsed)


def _template_retained_ids(aws, stack_id):
    response = aws('cloudformation', 'get-template', '--stack-name', stack_id)
    body = response.get('TemplateBody') if isinstance(response, dict) else None
    if isinstance(body, dict):
        return _retained_ids_from_mapping(body)
    require(isinstance(body, str) and bool(body.strip()),
            'Stack resource deletion was not confirmed: missing stack template')
    trimmed = body.lstrip('\ufeff').lstrip()
    if trimmed.startswith('{'):
        return _parse_json_template(trimmed)
    return _retained_ids_from_yaml(body)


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
