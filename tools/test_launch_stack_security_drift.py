"""Unit tests for Launch Stack security-control drift verification."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from launch_stack_observations import ObservationError
import launch_stack_security_drift as drift

REPO_ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'https://d111111abcdef8.cloudfront.net'
STACK_NAME = 'honua-gate-drift-1'


def _managed_rule(name: str, action: str = 'None') -> dict:
    return {
        'Name': name,
        'OverrideAction': {action: {}},
        'Statement': {'ManagedRuleGroupStatement': {'VendorName': 'AWS', 'Name': name}},
    }


def _complete_summaries() -> list[dict]:
    entries = (
        ('WebAcl', 'AWS::WAFv2::WebACL', 'web-acl-1'),
        ('Alb', 'AWS::ElasticLoadBalancingV2::LoadBalancer', 'alb-1'),
        ('Listener', 'AWS::ElasticLoadBalancingV2::Listener', 'listener-1'),
        ('OriginHeaderRule', 'AWS::ElasticLoadBalancingV2::ListenerRule', 'rule-1'),
        ('Distribution', 'AWS::CloudFront::Distribution', 'dist-1'),
        ('Database', 'AWS::RDS::DBInstance', 'db-1'),
        ('FilesBucket', 'AWS::S3::Bucket', 'files-bucket-1'),
        ('JobOutputsBucket', 'AWS::S3::Bucket', 'jobs-bucket-1'),
    )
    return [
        {'LogicalResourceId': logical, 'ResourceType': kind,
         'PhysicalResourceId': physical, 'ResourceStatus': 'CREATE_COMPLETE'}
        for logical, kind, physical in entries
    ]


def _secure_bucket_props() -> dict:
    return {
        'PublicAccessBlockConfiguration': {
            'BlockPublicAcls': True,
            'BlockPublicPolicy': True,
            'IgnorePublicAcls': True,
            'RestrictPublicBuckets': True,
        },
        'BucketEncryption': {
            'ServerSideEncryptionConfiguration': [{'ServerSideEncryptionByDefault': {'SSEAlgorithm': 'aws:kms'}}],
        },
    }


def _edge_resources() -> dict:
    secret_ref = '{{resolve:secretsmanager:origin-secret:SecretString}}'
    rules = [
        _managed_rule('AWSManagedRulesCommonRuleSet'),
        _managed_rule('AWSManagedRulesKnownBadInputsRuleSet'),
        _managed_rule('AWSManagedRulesBotControlRuleSet'),
    ]
    return {
        'WebAcl': {'Type': 'AWS::WAFv2::WebACL', 'Properties': {'Rules': rules}},
        'Alb': {'Type': 'AWS::ElasticLoadBalancingV2::LoadBalancer',
                'Properties': {'Scheme': 'internal', 'Type': 'application'}},
        'Listener': {'Type': 'AWS::ElasticLoadBalancingV2::Listener',
                     'Properties': {'DefaultActions': [
                         {'Type': 'fixed-response', 'FixedResponseConfig': {'StatusCode': '403'}},
                     ]}},
        'OriginHeaderRule': {'Type': 'AWS::ElasticLoadBalancingV2::ListenerRule', 'Properties': {
            'Conditions': [{'Field': 'http-header', 'HttpHeaderConfig': {
                'HttpHeaderName': 'X-Honua-Origin', 'Values': [secret_ref],
            }}],
            'Actions': [{'Type': 'forward', 'TargetGroupArn': {'Ref': 'Targets'}}],
        }},
        'Distribution': {'Type': 'AWS::CloudFront::Distribution', 'Properties': {
            'DistributionConfig': {'Enabled': True, 'Origins': [{
                'Id': 'honua',
                'OriginCustomHeaders': [{'HeaderName': 'X-Honua-Origin', 'HeaderValue': secret_ref}],
            }]},
        }},
    }


def _secure_template() -> dict:
    return {
        'Resources': {
            **_edge_resources(),
            'Database': {
                'Type': 'AWS::RDS::DBInstance',
                'Properties': {'PubliclyAccessible': False, 'StorageEncrypted': True},
            },
            'FilesBucket': {'Type': 'AWS::S3::Bucket', 'Properties': _secure_bucket_props()},
            'JobOutputsBucket': {'Type': 'AWS::S3::Bucket', 'Properties': _secure_bucket_props()},
        },
    }


def _stack_doc() -> dict:
    return {
        'StackName': STACK_NAME,
        'StackStatus': 'CREATE_COMPLETE',
        'Parameters': [{'ParameterKey': 'Protection', 'ParameterValue': 'Contain'}],
        'Outputs': [{'OutputKey': 'HonuaUrl', 'OutputValue': ORIGIN}],
    }


class _FakeDriftAws:
    def __init__(self, *, template: dict | None = None, drift_status: str = 'IN_SYNC') -> None:
        self.template = template if template is not None else _secure_template()
        self.summaries = _complete_summaries()
        self.drift_status = drift_status
        self.poll_count = 0

    def __call__(self, *command: str) -> dict:
        _, operation, *_ = command
        if operation == 'describe-stacks':
            return {'Stacks': [_stack_doc()]}
        if operation == 'list-stack-resources':
            return {'StackResourceSummaries': self.summaries}
        if operation == 'get-template':
            return {'TemplateBody': self.template}
        if operation == 'detect-stack-drift':
            return {'StackDriftDetectionId': 'det-123'}
        if operation == 'describe-stack-drift-detection-status':
            self.poll_count += 1
            if self.poll_count == 1:
                return {'DetectionStatus': 'DETECTION_IN_PROGRESS'}
            return {
                'DetectionStatus': 'DETECTION_COMPLETE',
                'StackDriftStatus': self.drift_status,
                'DriftedStackResourceCount': 0 if self.drift_status == 'IN_SYNC' else 1,
            }
        if operation == 'describe-stack-resource-drifts':
            return {'StackResourceDrifts': [{'LogicalResourceId': 'WebAcl', 'StackResourceDriftStatus': 'MODIFIED'}]}
        raise AssertionError(f'unexpected aws call: {command}')


def _https_response(url: str, extra_console_headers: tuple[tuple[str, str], ...]) -> dict:
    if url.endswith('/console/'):
        headers = [
            ('Strict-Transport-Security', 'max-age=31536000; includeSubDomains; preload'),
            ('X-Content-Type-Options', 'nosniff'),
            ('X-Frame-Options', 'SAMEORIGIN'),
            *extra_console_headers,
        ]
        return {'url': url, 'status': 200, 'redirected': False, 'headers': headers}
    return {
        'url': url,
        'status': 200,
        'redirected': False,
        'headers': [
            ('Strict-Transport-Security', 'max-age=31536000; includeSubDomains; preload'),
            ('X-Content-Type-Options', 'nosniff'),
            ('X-Frame-Options', 'DENY'),
        ],
    }


def _fake_https(url: str, *, follow_redirects: bool = True, headers: dict | None = None) -> dict:
    assert follow_redirects is False
    if url.endswith('/console/'):
        assert headers and 'User-Agent' in headers
    return _https_response(url, (('Content-Security-Policy', "default-src 'self'; object-src 'none'"),))


def _fake_https_no_csp(url: str, *, follow_redirects: bool = True, headers: dict | None = None) -> dict:
    assert follow_redirects is False
    if url.endswith('/console/'):
        assert headers and 'User-Agent' in headers
    return _https_response(url, ())


def _instant_clients(aws: _FakeDriftAws) -> drift.DriftClients:
    wait = drift.DriftWait(timeout_s=10.0, poll_s=0.0, sleep=lambda _s: None)
    return drift.DriftClients(aws=aws, request=_fake_https, wait=wait)


def test_verify_launch_stack_security_drift_passes_when_all_controls_hold() -> None:
    report = drift.verify_launch_stack_security_drift(_instant_clients(_FakeDriftAws()), STACK_NAME)
    assert report['status'] == 'PASS'
    assert report['checks']['stackDrift']['stackDriftStatus'] == 'IN_SYNC'
    assert report['checks']['cloudfrontHeaders']['consoleCspPresent'] is True
    assert set(report['checks']['wafManagedRules']['enforcedRuleGroups']) >= set(drift.REQUIRED_WAF_MANAGED_RULES)
    assert report['checks']['albOriginHeader']['originRules'] == ['OriginHeaderRule']
    assert report['checks']['privateRdsAndS3']['s3Buckets'] == ['FilesBucket', 'JobOutputsBucket']


def test_verify_launch_stack_security_drift_fails_closed_on_stack_drift() -> None:
    with pytest.raises(ObservationError, match=r'DRIFTED.*WebAcl\(MODIFIED\)'):
        drift.verify_launch_stack_security_drift(
            _instant_clients(_FakeDriftAws(drift_status='DRIFTED')), STACK_NAME,
        )


def test_verify_cloudfront_fails_without_csp() -> None:
    with pytest.raises(ObservationError, match='Content-Security-Policy'):
        drift.verify_cloudfront_hsts_and_csp(_fake_https_no_csp, ORIGIN)


def test_verify_cloudfront_rejects_console_403_and_sends_waf_allowed_headers() -> None:
    seen: list[dict | None] = []

    def console_403(url: str, *, follow_redirects: bool = True, headers: dict | None = None) -> dict:
        assert follow_redirects is False
        seen.append(headers)
        resp = _https_response(url, (('Content-Security-Policy', "default-src 'self'"),))
        if url.endswith('/console/'):
            resp['status'] = 403
        return resp

    with pytest.raises(ObservationError, match='HTTP 200'):
        drift.verify_cloudfront_hsts_and_csp(console_403, ORIGIN)
    assert seen and seen[0] is not None and 'User-Agent' in seen[0]


def test_verify_waf_fails_when_managed_rule_is_counted_or_missing() -> None:
    tpl = copy.deepcopy(_secure_template())
    tpl['Resources']['WebAcl']['Properties']['Rules'] = [
        _managed_rule('AWSManagedRulesCommonRuleSet', action='Count'),
        _managed_rule('AWSManagedRulesKnownBadInputsRuleSet'),
        _managed_rule('AWSManagedRulesBotControlRuleSet'),
    ]
    with pytest.raises(ObservationError, match='AWSManagedRulesCommonRuleSet'):
        drift.verify_waf_managed_rules(tpl, _stack_doc(), _complete_summaries())


def test_verify_alb_fails_when_origin_header_secret_is_missing() -> None:
    tpl = copy.deepcopy(_secure_template())
    tpl['Resources']['Distribution']['Properties']['DistributionConfig']['Origins'][0]['OriginCustomHeaders'] = []
    with pytest.raises(ObservationError, match='X-Honua-Origin'):
        drift.verify_alb_origin_header_guard(tpl, _stack_doc(), _complete_summaries())


def test_verify_alb_fails_when_additional_forwarding_rule_bypasses_origin_header() -> None:
    tpl = copy.deepcopy(_secure_template())
    tpl['Resources']['BypassRule'] = {
        'Type': 'AWS::ElasticLoadBalancingV2::ListenerRule',
        'Properties': {
            'ListenerArn': {'Ref': 'Listener'},
            'Conditions': [{'Field': 'path-pattern', 'PathPatternConfig': {'Values': ['/api/*']}}],
            'Actions': [{'Type': 'forward', 'TargetGroupArn': {'Ref': 'Targets'}}],
        },
    }
    summaries = [
        *_complete_summaries(),
        {'LogicalResourceId': 'BypassRule', 'ResourceType': 'AWS::ElasticLoadBalancingV2::ListenerRule',
         'PhysicalResourceId': 'rule-bypass', 'ResourceStatus': 'CREATE_COMPLETE'},
    ]
    with pytest.raises(ObservationError, match='BypassRule'):
        drift.verify_alb_origin_header_guard(tpl, _stack_doc(), summaries)


def test_verify_private_rds_and_s3_fails_on_public_bucket() -> None:
    tpl = copy.deepcopy(_secure_template())
    tpl['Resources']['FilesBucket']['Properties']['PublicAccessBlockConfiguration']['BlockPublicPolicy'] = False
    with pytest.raises(ObservationError, match='FilesBucket.*block all public access'):
        drift.verify_private_rds_and_s3_posture(tpl, _stack_doc(), _complete_summaries())


@pytest.mark.parametrize('operation', [
    'describe-stacks', 'list-stack-resources', 'get-template', 'detect-stack-drift',
    'describe-stack-drift-detection-status',
])
def test_an_empty_aws_answer_fails_without_a_report(tmp_path, monkeypatch, operation) -> None:
    answers = _FakeDriftAws()
    monkeypatch.setattr(drift, 'AwsJsonTransport', lambda _region: (
        lambda *command: {} if command[1] == operation else answers(*command)))
    monkeypatch.setattr(drift, '_StrictHttpsTransport', lambda: _fake_https)
    out = tmp_path / 'report.json'
    assert drift.main(['--stack-name', STACK_NAME, '--out', str(out)]) == 1
    assert not out.exists()


def test_no_workflow_runs_the_check_without_a_role_that_may_read_drift() -> None:
    workflows = (REPO_ROOT / '.github' / 'workflows').glob('*.yml')
    assert not [path.name for path in workflows if 'launch_stack_security_drift.py' in path.read_text(encoding='utf-8')]
