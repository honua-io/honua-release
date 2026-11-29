"""Template-backed Redis-off and Hardened profile checks for Launch Stack qualification."""
from __future__ import annotations

from cfn_template import TemplateContext, TemplateError, collect_nested_names, is_cfn_value_present
from launch_stack_observations import ObservationError, one, require, server_container

REQUIRED_PROTECTION = 'Contain'
ELASTICACHE_PREFIX = 'AWS::ElastiCache::'
REDIS_TOKEN = 'redis'
COMPLETE_STATUSES = frozenset({'CREATE_COMPLETE', 'UPDATE_COMPLETE'})
PROTECTED_STAGES = frozenset({'Contain', 'Strict'})


def _raw_server_container(template: dict) -> dict:
    resources = template.get('Resources')
    task_res = resources.get('ServerTask') if isinstance(resources, dict) else None
    require(isinstance(task_res, dict) and task_res.get('Type') == 'AWS::ECS::TaskDefinition',
            'Missing ServerTask template resource')
    props = task_res.get('Properties')
    require(isinstance(props, dict), 'Missing ServerTask template properties')
    return server_container(props.get('ContainerDefinitions', []))


def _resolved_entry_names(container: dict) -> list[str]:
    names: list[str] = []
    for section in ('Environment', 'Secrets'):
        entries = container.get(section)
        if entries is None:
            continue
        require(isinstance(entries, list), f'Invalid ECS server container {section} definition')
        for entry in entries:
            name = entry.get('Name') if isinstance(entry, dict) else None
            require(isinstance(name, str) and bool(name.strip()),
                    'Unresolved ECS server container environment or secret name')
            names.append(name)
    return names


def verify_redis_off(summaries: list[dict], template: dict, stack: dict | None = None) -> None:
    for item in summaries:
        kind = str(item.get('ResourceType', ''))
        logical = str(item.get('LogicalResourceId', ''))
        require(not kind.startswith(ELASTICACHE_PREFIX) and REDIS_TOKEN not in logical.lower(),
                'Redis resource detected in stack; Launch Stack must be Redis-off')
    one([r for r in summaries if r.get('LogicalResourceId') == 'ServerTask'],
        'Missing ServerTask stack resource')
    raw_container = _raw_server_container(template)
    resolved_props = _resolved_props(TemplateContext(template, stack), 'ServerTask', 'AWS::ECS::TaskDefinition')
    resolved_container = server_container(resolved_props.get('ContainerDefinitions', []))
    names = _resolved_entry_names(resolved_container)
    names.extend(collect_nested_names(raw_container.get('Environment')))
    names.extend(collect_nested_names(raw_container.get('Secrets')))
    require(all(REDIS_TOKEN not in name.lower() for name in names),
            'Redis configuration detected in ECS server task definition')


def _required_hardened_resources(summaries: list[dict]) -> dict[str, str]:
    required_types = (
        ('waf', 'AWS::WAFv2::WebACL'),
        ('distribution', 'AWS::CloudFront::Distribution'),
        ('database', 'AWS::RDS::DBInstance'),
        ('alb', 'AWS::ElasticLoadBalancingV2::LoadBalancer'),
        ('protection', 'Custom::InstallProtection'),
    )
    found: dict[str, str] = {}
    for key, resource_type in required_types:
        matches = [r for r in summaries if r.get('ResourceType') == resource_type]
        entry = one(matches, f'Hardened profile requires {resource_type}')
        require(entry.get('ResourceStatus') in COMPLETE_STATUSES and entry.get('PhysicalResourceId'),
                f'Hardened resource {resource_type} is not complete')
        found[key] = str(entry.get('LogicalResourceId', ''))
    endpoints = [
        r for r in summaries
        if r.get('ResourceType') == 'AWS::EC2::VPCEndpoint' and r.get('ResourceStatus') in COMPLETE_STATUSES
    ]
    require(len(endpoints) > 0, 'Hardened profile requires active private VPC endpoints')
    return found


def _resolved_props(ctx: TemplateContext, logical_id: str, expected_type: str) -> dict:
    try:
        return ctx.resolved_properties(logical_id, expected_type)
    except TemplateError as error:
        raise ObservationError(str(error)) from None


def _verify_hardened_template_controls(ctx: TemplateContext, logical_ids: dict[str, str]) -> None:
    db = _resolved_props(ctx, logical_ids['database'], 'AWS::RDS::DBInstance')
    require(db.get('PubliclyAccessible') is False and db.get('StorageEncrypted') is True,
            'RDS database must be private and encrypted for Hardened profile')
    alb = _resolved_props(ctx, logical_ids['alb'], 'AWS::ElasticLoadBalancingV2::LoadBalancer')
    require(alb.get('Scheme') == 'internal', 'Load balancer must be internal for Hardened profile')
    prot = _resolved_props(ctx, logical_ids['protection'], 'Custom::InstallProtection')
    require(prot.get('DatabaseInstance') == {'Ref': logical_ids['database']}
            and prot.get('ProtectDatabase') == 'true', 'RDS DeletionProtection must be enabled')
    require(prot.get('LoadBalancerArn') == {'Ref': logical_ids['alb']}
            and prot.get('ProtectLoadBalancer') == 'true', 'ALB deletion protection must be enabled')
    dist = _resolved_props(ctx, logical_ids['distribution'], 'AWS::CloudFront::Distribution')
    dist_cfg = dist.get('DistributionConfig')
    require(isinstance(dist_cfg, dict) and dist_cfg.get('Enabled') is True
            and is_cfn_value_present(dist_cfg.get('WebACLId')),
            'CloudFront distribution must be enabled with an attached WAF WebACL')


def verify_hardened_profile(stack: dict, summaries: list[dict], template: dict) -> None:
    logical_ids = _required_hardened_resources(summaries)
    params = {p.get('ParameterKey'): p.get('ParameterValue') for p in stack.get('Parameters', [])}
    ctx = TemplateContext(template, stack)
    require(params.get('Protection') == REQUIRED_PROTECTION,
            'Stack Protection parameter must be Contain')
    require(params.get('DatabaseDeletionProtection', 'true') == 'true'
            and ctx.parameters.get('DatabaseDeletionProtection', 'true') == 'true',
            'RDS DeletionProtection must be enabled')
    outputs = {o.get('OutputKey'): o.get('OutputValue') for o in stack.get('Outputs', [])}
    if 'ProtectionStage' in outputs:
        require(outputs['ProtectionStage'] in PROTECTED_STAGES, 'Stack ProtectionStage is not hardened')
    _verify_hardened_template_controls(ctx, logical_ids)
