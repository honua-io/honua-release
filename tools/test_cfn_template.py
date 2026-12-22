"""Fail-closed unit tests for CloudFormation template parsing and profile checks."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from cfn_template import NO_VALUE, TemplateContext, TemplateError, parse_template_body
from launch_stack_observations import (
    ObservationError, ReadinessContext, ready_targets, task_definition,
)
from launch_stack_profile import verify_hardened_profile, verify_redis_off
from test_launch_stack_observations import IMAGE, MAPPED_IMAGE, base_template
from test_run_launch_stack_qualification import (
    FRONTEND_ORIGIN, IMAGE_REF, STACK, STACK_ID, _hardened_resources,
)


def _bot_control_rule() -> dict:
    return {
        'Fn::If': [
            'ProtectionEnforcing',
            {
                'Name': 'BotControl',
                'OverrideAction': {'None': {}},
                'Statement': {
                    'ManagedRuleGroupStatement': {
                        'VendorName': 'AWS',
                        'Name': 'AWSManagedRulesBotControlRuleSet',
                    },
                },
            },
            {'Ref': 'AWS::NoValue'},
        ],
    }


def hardened_template() -> dict:
    tpl = base_template()
    tpl['Parameters'].update({
        'Protection': {'Type': 'String', 'Default': 'Contain'},
        'DatabaseDeletionProtection': {'Type': 'String', 'Default': 'true'},
        'WebAclArn': {'Type': 'String', 'Default': ''},
    })
    tpl['Conditions'].update({
        'ProtectionWatch': {'Fn::Equals': [{'Ref': 'Protection'}, 'Watch']},
        'ProtectionEnforcing': {'Fn::Not': [{'Condition': 'ProtectionWatch'}]},
        'ProtectDatabase': {'Fn::Or': [
            {'Condition': 'ProtectionEnforcing'},
            {'Fn::Equals': [{'Ref': 'DatabaseDeletionProtection'}, 'true']},
        ]},
        'HasWebAcl': {'Fn::Not': [{'Fn::Equals': [{'Ref': 'WebAclArn'}, '']}]},
        'LocalWaf': {'Fn::And': [
            {'Fn::Equals': [{'Ref': 'AWS::Region'}, 'us-east-1']},
            {'Fn::Equals': [{'Ref': 'WebAclArn'}, '']},
        ]},
    })
    tpl['Resources']['ServerTask']['Properties']['ContainerDefinitions'][0]['Environment'] = [
        {'Name': 'ASPNETCORE_ENVIRONMENT', 'Value': 'Production'},
    ]
    tpl['Resources'].update({
        'Database': {
            'Type': 'AWS::RDS::DBInstance',
            'Properties': {'PubliclyAccessible': False, 'StorageEncrypted': True},
        },
        'Alb': {
            'Type': 'AWS::ElasticLoadBalancingV2::LoadBalancer',
            'Properties': {'Type': 'application', 'Scheme': 'internal'},
        },
        'InstallProtection': {
            'Type': 'Custom::InstallProtection',
            'Properties': {
                'DatabaseInstance': {'Ref': 'Database'},
                'LoadBalancerArn': {'Ref': 'Alb'},
                'ProtectDatabase': {'Fn::If': ['ProtectDatabase', 'true', 'false']},
                'ProtectLoadBalancer': {'Fn::If': ['ProtectionEnforcing', 'true', 'false']},
            },
        },
        'WebAcl': {'Type': 'AWS::WAFv2::WebACL', 'Properties': {'Rules': [_bot_control_rule()]}},
        'Distribution': {
            'Type': 'AWS::CloudFront::Distribution',
            'Properties': {'DistributionConfig': {
                'Enabled': True,
                'WebACLId': {'Fn::If': [
                    'HasWebAcl',
                    {'Fn::GetAtt': ['ImportedWebAclCheck', 'WebAclArn']},
                    {'Fn::If': ['LocalWaf', {'Fn::GetAtt': ['WebAcl', 'Arn']}, {'Ref': 'AWS::NoValue'}]},
                ]},
            }},
        },
    })
    return tpl

ROOT = Path(__file__).resolve().parents[1]

YAML_TEMPLATE = f"""
Parameters:
  CpuArchitecture:
    Type: String
    Default: X86_64
  ServerImageUri:
    Type: String
    Default: ""
Mappings:
  Published:
    Server:
      Image: {MAPPED_IMAGE}
Conditions:
  ServerImageOverride: !Not [!Equals [!Ref ServerImageUri, ""]]
Resources:
  ServerTask:
    Type: AWS::ECS::TaskDefinition
    Properties:
      RequiresCompatibilities: [FARGATE]
      NetworkMode: awsvpc
      RuntimePlatform:
        CpuArchitecture: !Ref CpuArchitecture
        OperatingSystemFamily: LINUX
      ContainerDefinitions:
        - Name: honua
          Essential: true
          Image: !If
            - ServerImageOverride
            - !Ref ServerImageUri
            - !FindInMap [Published, Server, Image]
          Environment:
            - !If [ServerImageOverride, {{Name: OVERRIDE, Value: "1"}}, !Ref "AWS::NoValue"]
"""


def _base_stack(**param_overrides: str) -> dict:
    params = {
        'Protection': 'Contain',
        'DatabaseDeletionProtection': 'true',
        'CpuArchitecture': 'ARM64',
        'ServerImageUri': IMAGE_REF,
        'WebAclArn': '',
    }
    params.update(param_overrides)
    return {
        'StackName': STACK,
        'StackId': STACK_ID,
        'Parameters': [{'ParameterKey': k, 'ParameterValue': v} for k, v in params.items()],
        'Outputs': [
            {'OutputKey': 'ProtectionStage', 'OutputValue': 'Contain'},
            {'OutputKey': 'HonuaUrl', 'OutputValue': FRONTEND_ORIGIN},
            {'OutputKey': 'ConsoleUrl', 'OutputValue': f'{FRONTEND_ORIGIN}/console/'},
            {'OutputKey': 'ConsoleObjectPrefix', 'OutputValue': 'console/2026.1-rc.2/console/'},
        ],
    }


def test_yaml_short_tags_resolve_find_in_map_and_override():
    doc = parse_template_body(YAML_TEMPLATE)
    default_def = task_definition(doc, _base_stack(ServerImageUri=''))
    assert default_def == {'declaredImage': MAPPED_IMAGE, 'cpuArchitecture': 'ARM64'}
    override_def = task_definition(doc, _base_stack(ServerImageUri=IMAGE, CpuArchitecture='X86_64'))
    assert override_def == {'declaredImage': IMAGE, 'cpuArchitecture': 'X86_64'}


def test_yaml_getatt_and_novalue_resolution():
    doc = parse_template_body(
        "Resources:\n  Dist:\n    Type: AWS::CloudFront::Distribution\n"
        "    Properties:\n      WebACLId: !GetAtt WebAcl.Arn\n      Empty: !Ref AWS::NoValue\n",
    )
    ctx = TemplateContext(doc)
    props = ctx.resolved_properties('Dist', 'AWS::CloudFront::Distribution')
    assert props == {'WebACLId': {'Fn::GetAtt': ['WebAcl', 'Arn']}}
    assert ctx.resolve({'Ref': 'AWS::NoValue'}) is NO_VALUE


def test_cyclic_and_unknown_conditions_fail_closed():
    doc = {'Conditions': {'A': {'Condition': 'B'}, 'B': {'Condition': 'A'}}, 'Resources': {}}
    with pytest.raises(TemplateError, match='cyclic'):
        TemplateContext(doc).eval_condition('A')
    with pytest.raises(TemplateError, match='Unknown'):
        TemplateContext({'Resources': {}}).eval_condition('Missing')


@pytest.mark.parametrize('mutation', [
    'missing-task', 'wrong-type', 'non-fargate', 'bridge-net', 'bad-arch',
    'windows-os', 'non-essential', 'mutable-image', 'missing-container',
])
def test_task_definition_fails_closed(mutation):
    tpl = hardened_template()
    task = tpl['Resources']['ServerTask']
    props = task['Properties']
    container = props['ContainerDefinitions'][0]
    if mutation == 'missing-task':
        del tpl['Resources']['ServerTask']
    elif mutation == 'wrong-type':
        task['Type'] = 'AWS::ECS::Service'
    elif mutation == 'non-fargate':
        props['RequiresCompatibilities'] = ['EC2']
    elif mutation == 'bridge-net':
        props['NetworkMode'] = 'bridge'
    elif mutation == 'bad-arch':
        props['RuntimePlatform']['CpuArchitecture'] = 'MIPS'
    elif mutation == 'windows-os':
        props['RuntimePlatform']['OperatingSystemFamily'] = 'WINDOWS'
    elif mutation == 'non-essential':
        container['Essential'] = False
    elif mutation == 'mutable-image':
        container['Image'] = 'ghcr.io/honua-io/honua-server:latest'
    else:
        props['ContainerDefinitions'] = [{'Name': 'sidecar', 'Essential': True, 'Image': IMAGE}]
    with pytest.raises(ObservationError):
        task_definition(tpl, _base_stack())


@pytest.mark.parametrize('location', [
    'env-direct', 'env-conditional', 'env-param-ref', 'env-unresolved-ref',
    'secrets-direct', 'secrets-conditional',
])
def test_verify_redis_off_catches_env_and_secret_variants(location):
    tpl = hardened_template()
    container = tpl['Resources']['ServerTask']['Properties']['ContainerDefinitions'][0]
    entry = {'Name': 'HONUA_REDIS_ENDPOINT', 'Value': 'rediss://internal:6379'}
    wrapped = {'Fn::If': ['ProtectionWatch', entry, {'Ref': 'AWS::NoValue'}]}
    if location == 'env-direct':
        container['Environment'].append(entry)
    elif location == 'env-conditional':
        container['Environment'].append(wrapped)
    elif location == 'env-param-ref':
        tpl['Parameters']['ConnectionSettingName'] = {'Type': 'String', 'Default': 'Redis__ConnectionString'}
        container['Environment'].append({'Name': {'Ref': 'ConnectionSettingName'}, 'Value': 'x'})
    elif location == 'env-unresolved-ref':
        container['Environment'].append({'Name': {'Ref': 'UnknownParam'}, 'Value': 'x'})
    elif location == 'secrets-direct':
        container['Secrets'] = [{'Name': 'Redis__Password', 'ValueFrom': 'arn'}]
    else:
        container['Secrets'] = [{'Fn::If': ['ProtectionWatch', {'Name': 'REDIS_SECRET'}, {'Ref': 'AWS::NoValue'}]}]
    pattern = 'Unresolved' if location == 'env-unresolved-ref' else 'Redis'
    with pytest.raises(ObservationError, match=pattern):
        verify_redis_off(_hardened_resources(), tpl, _base_stack())


def _set_output(stack: dict, key: str, value: str | None) -> None:
    filtered = [o for o in stack['Outputs'] if o['OutputKey'] != key]
    if value is not None:
        filtered.append({'OutputKey': key, 'OutputValue': value})
    stack['Outputs'] = filtered


def _mutate_hardened_case(mutation: str, tpl: dict) -> tuple[dict, list[dict]]:
    stack, summaries = _base_stack(), _hardened_resources()
    res = tpl['Resources']
    bot_rule = res['WebAcl']['Properties']['Rules'][0]['Fn::If'][1]
    mutators = {
        'db-public': lambda: res['Database']['Properties'].__setitem__('PubliclyAccessible', True),
        'db-unencrypted': lambda: res['Database']['Properties'].__setitem__('StorageEncrypted', False),
        'alb-public': lambda: res['Alb']['Properties'].__setitem__('Scheme', 'internet-facing'),
        'wrong-db-ref': lambda: res['InstallProtection']['Properties'].__setitem__('DatabaseInstance', {'Ref': 'OtherDb'}),
        'wrong-alb-ref': lambda: res['InstallProtection']['Properties'].__setitem__('LoadBalancerArn', {'Ref': 'OtherAlb'}),
        'protect-db-false': lambda: res['InstallProtection']['Properties'].__setitem__('ProtectDatabase', 'false'),
        'protect-alb-false': lambda: res['InstallProtection']['Properties'].__setitem__('ProtectLoadBalancer', 'false'),
        'dist-disabled': lambda: res['Distribution']['Properties']['DistributionConfig'].__setitem__('Enabled', False),
        'no-waf-west-region': lambda: stack.__setitem__('StackId', STACK_ID.replace(':us-east-1:', ':us-west-2:')),
        'missing-bot-control': lambda: res['WebAcl']['Properties'].__setitem__('Rules', []),
        'count-only-bot-control': lambda: bot_rule.__setitem__('OverrideAction', {'Count': {}}),
        'missing-console-url': lambda: _set_output(stack, 'ConsoleUrl', None),
        'http-console-url': lambda: _set_output(stack, 'ConsoleUrl', 'http://x/console/'),
        'missing-console-prefix': lambda: _set_output(stack, 'ConsoleObjectPrefix', None),
        'empty-console-prefix': lambda: _set_output(stack, 'ConsoleObjectPrefix', '   '),
    }
    if mutation in mutators:
        mutators[mutation]()
        return stack, summaries
    if mutation == 'db-param-false':
        return _base_stack(DatabaseDeletionProtection='false'), summaries
    if mutation == 'db-default-false':
        stack['Parameters'] = [p for p in stack['Parameters'] if p['ParameterKey'] != 'DatabaseDeletionProtection']
        tpl['Parameters']['DatabaseDeletionProtection']['Default'] = 'false'
        return stack, summaries
    if mutation == 'missing-console-bundle':
        return stack, [s for s in summaries if s['ResourceType'] != 'Custom::VerifiedConsoleBundle']
    if mutation == 'incomplete-console-bundle':
        return stack, [
            {**s, 'ResourceStatus': 'CREATE_IN_PROGRESS'} if s['LogicalResourceId'] == 'ConsoleBundle' else s
            for s in summaries
        ]
    return stack, [s for s in summaries if s['ResourceType'] != 'Custom::InstallProtection']


@pytest.mark.parametrize('mutation', [
    'db-public', 'db-unencrypted', 'db-param-false', 'db-default-false',
    'alb-public', 'missing-install-protection', 'wrong-db-ref', 'wrong-alb-ref',
    'protect-db-false', 'protect-alb-false', 'dist-disabled', 'no-waf-west-region',
    'missing-bot-control', 'count-only-bot-control', 'missing-console-url',
    'http-console-url', 'missing-console-prefix', 'empty-console-prefix',
    'missing-console-bundle', 'incomplete-console-bundle',
])
def test_verify_hardened_profile_fails_closed(mutation):
    tpl = hardened_template()
    stack, summaries = _mutate_hardened_case(mutation, tpl)
    with pytest.raises(ObservationError):
        verify_hardened_profile(stack, summaries, tpl)


def _deletion_protection_template(default: str = 'true') -> dict:
    """The hardened template after DatabaseDeletionProtection became one DeletionProtection input."""
    tpl = hardened_template()
    tpl['Parameters'].pop('DatabaseDeletionProtection')
    tpl['Parameters']['DeletionProtection'] = {'Type': 'String', 'Default': default}
    tpl['Conditions']['ProtectDatabase']['Fn::Or'][1] = {'Fn::Equals': [{'Ref': 'DeletionProtection'}, 'true']}
    return tpl


def _deletion_protection_stack(value: str | None) -> dict:
    stack = _base_stack()
    params = [p for p in stack['Parameters'] if p['ParameterKey'] != 'DatabaseDeletionProtection']
    if value is not None:
        params.append({'ParameterKey': 'DeletionProtection', 'ParameterValue': value})
    stack['Parameters'] = params
    return stack


def test_verify_hardened_profile_reads_the_deletion_protection_input():
    verify_hardened_profile(_deletion_protection_stack('true'), _hardened_resources(), _deletion_protection_template())
    with pytest.raises(ObservationError, match='DeletionProtection'):
        verify_hardened_profile(_deletion_protection_stack('false'), _hardened_resources(),
                                _deletion_protection_template())
    with pytest.raises(ObservationError, match='DeletionProtection'):
        verify_hardened_profile(_deletion_protection_stack(None), _hardened_resources(),
                                _deletion_protection_template(default='false'))


def test_verify_hardened_profile_accepts_imported_web_acl_outside_us_east_1():
    tpl = hardened_template()
    stack = _base_stack(WebAclArn='arn:aws:wafv2:us-east-1:000000000000:global/webacl/imported/1234')
    stack['StackId'] = STACK_ID.replace(':us-east-1:', ':us-west-2:')
    verify_hardened_profile(stack, _hardened_resources(), tpl)


def _readiness_stub(state: str = 'OK', healthy: float = 1.0, unhealthy: float = 0.0):
    def stub(_service, operation, *args):
        if operation == 'describe-alarms':
            return {'MetricAlarms': [
                {'AlarmName': 'a-no', 'StateValue': state, 'Namespace': 'AWS/ApplicationELB',
                 'MetricName': 'HealthyHostCount',
                 'Dimensions': [{'Name': 'LoadBalancer', 'Value': 'app/alb/1'},
                                {'Name': 'TargetGroup', 'Value': 'targetgroup/tg/1'}]},
                {'AlarmName': 'a-un', 'StateValue': state, 'Namespace': 'AWS/ApplicationELB',
                 'MetricName': 'UnHealthyHostCount',
                 'Dimensions': [{'Name': 'LoadBalancer', 'Value': 'app/alb/1'},
                                {'Name': 'TargetGroup', 'Value': 'targetgroup/tg/1'}]},
            ]}
        metric = args[args.index('--metric-name') + 1]
        val = healthy if metric == 'HealthyHostCount' else unhealthy
        return {'Datapoints': [{'Timestamp': '2026-11-29T06:00:00Z', 'Minimum': val, 'Maximum': val}]}

    return stub


def test_ready_targets_requires_alarms_and_positive_alb_metrics():
    tpl = hardened_template()
    tasks = [{'startedAt': '2026-11-29T05:55:00Z',
              'containers': [{'name': 'honua', 'networkInterfaces': [{'privateIpv4Address': '10.0.0.5'}]}]}]
    tg_arn = 'arn:aws:elasticloadbalancing:us-east-1:000000000000:targetgroup/tg/1'
    alarms = {'OpsAlarmNoHealthyTargets': 'a-no', 'OpsAlarmUnhealthyTargets': 'a-un'}
    with pytest.raises(ObservationError, match='Missing required readiness alarm'):
        ready_targets(_readiness_stub(), tasks, ReadinessContext(tpl, _base_stack(), tg_arn, {}))
    ready_targets(_readiness_stub(state='INSUFFICIENT_DATA', healthy=1.0, unhealthy=0.0),
                  tasks, ReadinessContext(tpl, _base_stack(), tg_arn, alarms))
    with pytest.raises(ObservationError, match='healthy target count'):
        ready_targets(_readiness_stub(healthy=0.0), tasks, ReadinessContext(tpl, _base_stack(), tg_arn, alarms))
    with pytest.raises(ObservationError, match='unhealthy targets'):
        ready_targets(_readiness_stub(unhealthy=1.0), tasks, ReadinessContext(tpl, _base_stack(), tg_arn, alarms))
    with pytest.raises(ObservationError, match='Missing readiness telemetry'):
        ready_targets(lambda s, op, *a: {'Datapoints': []} if op == 'get-metric-statistics'
                      else _readiness_stub()(s, op, *a),
                      tasks, ReadinessContext(tpl, _base_stack(), tg_arn, alarms))
    with pytest.raises(ObservationError, match='do not match stack target group'):
        ready_targets(_readiness_stub(), tasks,
                      ReadinessContext(tpl, _base_stack(), 'arn:aws:elasticloadbalancing:us-east-1:000000000000:targetgroup/other/2', alarms))
    fresh_tasks = [{'startedAt': '2026-11-29T06:01:00Z',
                    'containers': [{'name': 'honua', 'networkInterfaces': [{'privateIpv4Address': '10.0.0.5'}]}]}]
    with pytest.raises(ObservationError, match='predates the current running tasks'):
        ready_targets(_readiness_stub(), fresh_tasks, ReadinessContext(tpl, _base_stack(), tg_arn, alarms))
    no_start_tasks = [{'containers': [{'name': 'honua', 'networkInterfaces': [{'privateIpv4Address': '10.0.0.5'}]}]}]
    with pytest.raises(ObservationError, match='start timestamp'):
        ready_targets(_readiness_stub(), no_start_tasks, ReadinessContext(tpl, _base_stack(), tg_arn, alarms))


def test_ready_targets_rejects_duplicate_and_invalid_task_ips():
    tpl = hardened_template()
    dup_tasks = [
        {'containers': [{'name': 'honua', 'networkInterfaces': [{'privateIpv4Address': '10.0.0.5'}]}]},
        {'containers': [{'name': 'honua', 'networkInterfaces': [{'privateIpv4Address': '10.0.0.5'}]}]},
    ]
    with pytest.raises(ObservationError, match='Duplicate'):
        ready_targets(lambda *_a: {}, dup_tasks, ReadinessContext(tpl))
    bad_tasks = [{'containers': [{'name': 'honua', 'networkInterfaces': [{'privateIpv4Address': 'not-an-ip'}]}]}]
    with pytest.raises(ObservationError, match='Invalid server network address'):
        ready_targets(lambda *_a: {}, bad_tasks, ReadinessContext(tpl))


def test_runs_itself_workflow_installs_pyyaml():
    workflow = yaml.safe_load((ROOT / '.github/workflows/produce-runs-itself-proof.yml').read_text(encoding='utf-8'))
    steps = workflow['jobs']['produce']['steps']
    assert any('pyyaml>=6.0' in str(step.get('run', '')) for step in steps)


@pytest.mark.parametrize('region,supported', [('us-east-1', True), ('eu-central-1', False)])
def test_contains_checks_list_membership(region, supported):
    stack = {'Parameters': [{'ParameterKey': 'Region', 'ParameterValue': region}]}
    context = TemplateContext({'Resources': {}}, stack)
    assert context.resolve({'Fn::Contains': [['us-east-1', 'us-west-2'], {'Ref': 'Region'}]}) is supported
