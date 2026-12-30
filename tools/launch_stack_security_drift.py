#!/usr/bin/env python3
"""Launch Stack security-control drift verifier (CloudFront HSTS/CSP, WAFv2, ALB header secret, RDS/S3)."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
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

from cfn_template import TemplateContext  # noqa: E402
from launch_stack_aws import AwsJsonTransport, extract_frontend_origin  # noqa: E402
from launch_stack_https import (  # noqa: E402
    CONSOLE_PATH,
    HEADER_CONTROL_RE,
    HTTP_OK,
    READINESS_PATH,
    call_console_request,
    checked_origin,
    hsts_age,
)
from launch_stack_observations import (  # noqa: E402
    ObservationError,
    one,
    require,
    resolved_properties,
    resource_summaries,
    stack_template,
)
from run_launch_stack_qualification import _StrictHttpsTransport  # noqa: E402

SCHEMA_VERSION = 'honua.launch-stack-security-drift/v1'
DEFAULT_REGION = 'us-east-1'
DEFAULT_DRIFT_TIMEOUT_S = 180.0
DEFAULT_DRIFT_POLL_S = 5.0
MIN_HSTS_AGE_SECONDS = 31536000
ORIGIN_HEADER_NAME = 'X-Honua-Origin'
REQUIRED_WAF_MANAGED_RULES = (
    'AWSManagedRulesCommonRuleSet',
    'AWSManagedRulesKnownBadInputsRuleSet',
    'AWSManagedRulesBotControlRuleSet',
)
REQUIRED_S3_PUBLIC_BLOCK_KEYS = (
    'BlockPublicAcls',
    'BlockPublicPolicy',
    'IgnorePublicAcls',
    'RestrictPublicBuckets',
)
COMPLETE_STATUSES = frozenset({'CREATE_COMPLETE', 'UPDATE_COMPLETE'})
DEFAULT_OUT_PATH = Path('launch-stack-security-drift.json')


@dataclass(frozen=True)
class DriftWait:
    """Polling limits for CloudFormation stack drift detection."""

    timeout_s: float = DEFAULT_DRIFT_TIMEOUT_S
    poll_s: float = DEFAULT_DRIFT_POLL_S
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class DriftClients:
    """AWS transport, HTTPS transport, and drift polling policy."""

    aws: Any
    request: Callable[..., dict]
    wait: DriftWait = DriftWait()


def _active_resources_by_type(summaries: list[dict], resource_type: str) -> list[dict]:
    return [
        item for item in summaries
        if item.get('ResourceType') == resource_type and item.get('ResourceStatus') in COMPLETE_STATUSES
    ]


def verify_stack_drift_in_sync(aws: Any, stack_identity: str, wait: DriftWait | None = None) -> dict[str, object]:
    """Run CloudFormation detect-stack-drift and require StackDriftStatus == IN_SYNC."""
    policy = wait or DriftWait()
    started = aws('cloudformation', 'detect-stack-drift', '--stack-name', stack_identity)
    detection_id = started.get('StackDriftDetectionId')
    require(isinstance(detection_id, str) and bool(detection_id), 'detect-stack-drift returned no detection ID')
    deadline = policy.clock() + policy.timeout_s
    row = _poll_drift_status(aws, detection_id, (deadline, policy))
    require(row.get('DetectionStatus') == 'DETECTION_COMPLETE',
            f'Stack drift detection did not complete ({row.get("DetectionStatus")})')
    drift_status = row.get('StackDriftStatus')
    if drift_status != 'IN_SYNC':
        detail = _drifted_resource_detail(aws, stack_identity, row)
        raise ObservationError(f'Stack drift status is {drift_status} (expected IN_SYNC): {detail}')
    return {
        'detectionId': detection_id,
        'stackDriftStatus': drift_status,
        'driftedResourceCount': row.get('DriftedStackResourceCount', 0),
    }


def _poll_drift_status(aws: Any, detection_id: str, limits: tuple[float, DriftWait]) -> dict:
    deadline, policy = limits
    while True:
        row = aws('cloudformation', 'describe-stack-drift-detection-status',
                  '--stack-drift-detection-id', detection_id)
        if row.get('DetectionStatus') != 'DETECTION_IN_PROGRESS':
            return row
        require(policy.clock() < deadline, f'Stack drift detection {detection_id} timed out')
        policy.sleep(policy.poll_s)


def _drifted_resource_detail(aws: Any, stack_identity: str, row: dict) -> str:
    drifts = aws('cloudformation', 'describe-stack-resource-drifts',
                 '--stack-name', stack_identity,
                 '--stack-resource-drift-status-filters', 'MODIFIED', 'DELETED')
    names = [
        f'{item.get("LogicalResourceId")}({item.get("StackResourceDriftStatus")})'
        for item in drifts.get('StackResourceDrifts', [])
    ]
    return ', '.join(names) if names else f'count={row.get("DriftedStackResourceCount", "unknown")}'


def _enforcing_managed_rule_names(rules: list[object]) -> set[str]:
    names: set[str] = set()
    for rule in rules:
        if not isinstance(rule, dict) or rule.get('OverrideAction') != {'None': {}}:
            continue
        stmt = rule.get('Statement')
        managed = stmt.get('ManagedRuleGroupStatement') if isinstance(stmt, dict) else None
        if isinstance(managed, dict) and managed.get('VendorName') == 'AWS' and isinstance(managed.get('Name'), str):
            names.add(managed['Name'])
    return names


def verify_waf_managed_rules(template: dict, stack: dict, summaries: list[dict]) -> dict[str, object]:
    """Assert the stack WebACL enforces required AWS managed WAFv2 rule groups."""
    web_acl = one(_active_resources_by_type(summaries, 'AWS::WAFv2::WebACL'),
                  'Security drift check requires one active AWS::WAFv2::WebACL')
    ctx = TemplateContext(template, stack)
    props = resolved_properties(ctx, web_acl['LogicalResourceId'], 'AWS::WAFv2::WebACL')
    rules = props.get('Rules')
    require(isinstance(rules, list), 'WebACL Rules must be a list')
    enforced = _enforcing_managed_rule_names(rules)
    missing = [name for name in REQUIRED_WAF_MANAGED_RULES if name not in enforced]
    require(not missing, f'WebACL missing enforced AWS managed rule groups: {", ".join(missing)}')
    return {'webAcl': web_acl['LogicalResourceId'], 'enforcedRuleGroups': sorted(enforced)}


def _has_origin_header_condition(rule_props: dict) -> bool:
    conditions = rule_props.get('Conditions')
    if not isinstance(conditions, list):
        return False
    for cond in conditions:
        if not isinstance(cond, dict) or cond.get('Field') != 'http-header':
            continue
        cfg = cond.get('HttpHeaderConfig')
        values = cfg.get('Values') if isinstance(cfg, dict) else None
        if isinstance(cfg, dict) and cfg.get('HttpHeaderName') == ORIGIN_HEADER_NAME and isinstance(values, list) and values:
            return True
    return False


def _origin_has_header(origin: object) -> bool:
    headers = origin.get('OriginCustomHeaders') if isinstance(origin, dict) else None
    if not isinstance(headers, list):
        return False
    return any(
        isinstance(h, dict) and h.get('HeaderName') == ORIGIN_HEADER_NAME and bool(h.get('HeaderValue'))
        for h in headers
    )


def _distribution_sends_origin_header(dist_cfg: dict) -> bool:
    origins = dist_cfg.get('Origins')
    return isinstance(origins, list) and any(_origin_has_header(origin) for origin in origins)


def _rule_targets_listener(rule_props: dict, listener_logical: str, listener_physical: str) -> bool:
    arn = rule_props.get('ListenerArn')
    if arn is None:
        return True
    return arn == {'Ref': listener_logical} or arn == listener_physical


def _rule_forwards_traffic(rule_props: dict) -> bool:
    actions = rule_props.get('Actions')
    return isinstance(actions, list) and any(
        isinstance(action, dict) and action.get('Type') == 'forward'
        for action in actions
    )


def _verify_listener_forwarding_rules(ctx: TemplateContext, listener_res: dict, summaries: list[dict]) -> list[str]:
    listener_logical = str(listener_res['LogicalResourceId'])
    listener_physical = str(listener_res.get('PhysicalResourceId', ''))
    rules = _active_resources_by_type(summaries, 'AWS::ElasticLoadBalancingV2::ListenerRule')
    forwarding: list[str] = []
    unguarded: list[str] = []
    for item in rules:
        logical = str(item['LogicalResourceId'])
        props = resolved_properties(ctx, logical, 'AWS::ElasticLoadBalancingV2::ListenerRule')
        if not _rule_targets_listener(props, listener_logical, listener_physical) or not _rule_forwards_traffic(props):
            continue
        forwarding.append(logical)
        if not _has_origin_header_condition(props):
            unguarded.append(logical)
    require(bool(forwarding), f'ALB requires a forwarding rule enforcing {ORIGIN_HEADER_NAME}')
    require(not unguarded, f'ALB forwarding rules missing {ORIGIN_HEADER_NAME}: {", ".join(unguarded)}')
    return forwarding


def verify_alb_origin_header_guard(template: dict, stack: dict, summaries: list[dict]) -> dict[str, object]:
    """Assert internal ALB blocks direct requests with 403 and enforces X-Honua-Origin on every forwarding rule."""
    ctx = TemplateContext(template, stack)
    alb_res = one(_active_resources_by_type(summaries, 'AWS::ElasticLoadBalancingV2::LoadBalancer'),
                  'Security drift check requires one active ALB')
    alb = resolved_properties(ctx, alb_res['LogicalResourceId'], 'AWS::ElasticLoadBalancingV2::LoadBalancer')
    require(alb.get('Scheme') == 'internal', 'ALB must remain internal')
    listener_res = one(_active_resources_by_type(summaries, 'AWS::ElasticLoadBalancingV2::Listener'),
                       'Security drift check requires one active ALB listener')
    listener = resolved_properties(ctx, listener_res['LogicalResourceId'], 'AWS::ElasticLoadBalancingV2::Listener')
    default_actions = listener.get('DefaultActions') or []
    has_default_403 = any(
        isinstance(a, dict) and a.get('Type') == 'fixed-response'
        and str((a.get('FixedResponseConfig') or {}).get('StatusCode')) == '403'
        for a in default_actions
    )
    require(has_default_403, 'ALB listener default action must return fixed-response 403')
    matched_rules = _verify_listener_forwarding_rules(ctx, listener_res, summaries)
    dist_res = one(_active_resources_by_type(summaries, 'AWS::CloudFront::Distribution'),
                   'Security drift check requires one active CloudFront distribution')
    dist = resolved_properties(ctx, dist_res['LogicalResourceId'], 'AWS::CloudFront::Distribution')
    require(_distribution_sends_origin_header(dist.get('DistributionConfig') or {}),
            f'CloudFront origin must inject {ORIGIN_HEADER_NAME} custom header')
    return {'alb': alb_res['LogicalResourceId'], 'listener': listener_res['LogicalResourceId'], 'originRules': matched_rules}


def verify_private_rds_and_s3_posture(template: dict, stack: dict, summaries: list[dict]) -> dict[str, object]:
    """Assert RDS instances are private/encrypted and all S3 buckets enforce PublicAccessBlock + encryption."""
    ctx = TemplateContext(template, stack)
    dbs = _active_resources_by_type(summaries, 'AWS::RDS::DBInstance')
    require(bool(dbs), 'Security drift check requires at least one active RDS DBInstance')
    for db_res in dbs:
        db = resolved_properties(ctx, db_res['LogicalResourceId'], 'AWS::RDS::DBInstance')
        require(db.get('PubliclyAccessible') is False and db.get('StorageEncrypted') is True,
                f'RDS {db_res["LogicalResourceId"]} must be private and encrypted')
    buckets = _active_resources_by_type(summaries, 'AWS::S3::Bucket')
    require(bool(buckets), 'Security drift check requires at least one active S3 bucket')
    for bucket_res in buckets:
        props = resolved_properties(ctx, bucket_res['LogicalResourceId'], 'AWS::S3::Bucket')
        pab = props.get('PublicAccessBlockConfiguration')
        require(isinstance(pab, dict) and all(pab.get(k) is True for k in REQUIRED_S3_PUBLIC_BLOCK_KEYS),
                f'S3 bucket {bucket_res["LogicalResourceId"]} must block all public access')
        enc = (props.get('BucketEncryption') or {}).get('ServerSideEncryptionConfiguration')
        require(isinstance(enc, list) and len(enc) > 0,
                f'S3 bucket {bucket_res["LogicalResourceId"]} must enable server-side encryption')
    return {
        'rdsInstances': [item['LogicalResourceId'] for item in dbs],
        's3Buckets': [item['LogicalResourceId'] for item in buckets],
    }


def _header_map(headers: list[tuple[str, str]]) -> dict[str, list[str]]:
    collected: dict[str, list[str]] = {}
    for name, value in headers:
        collected.setdefault(name.lower(), []).append(value.strip())
    return collected


def _single_header(headers: dict[str, list[str]], name: str, reason: str) -> str:
    values = headers.get(name, [])
    require(len(values) == 1, reason)
    return values[0]


def verify_cloudfront_hsts_and_csp(request: Callable[..., dict], origin: str) -> dict[str, object]:
    """Assert live CloudFront Console and API responses enforce hardened HSTS, CSP, and framing headers."""
    clean_origin = checked_origin(origin)
    console_resp = call_console_request(request, clean_origin + CONSOLE_PATH)
    require(console_resp.get('status') == HTTP_OK and console_resp.get('redirected') is False,
            'Console endpoint did not return an unredirected HTTP 200 response')
    console_hdrs = _header_map(console_resp.get('headers') or [])
    console_hsts = hsts_age(console_resp.get('headers') or [])
    csp = _single_header(console_hdrs, 'content-security-policy', 'Console response missing Content-Security-Policy')
    require(bool(csp) and not HEADER_CONTROL_RE.search(csp), 'Console Content-Security-Policy header is invalid')
    require(_single_header(console_hdrs, 'x-content-type-options', 'Missing X-Content-Type-Options') == 'nosniff',
            'Console X-Content-Type-Options must be nosniff')
    require(_single_header(console_hdrs, 'x-frame-options', 'Missing X-Frame-Options') == 'SAMEORIGIN',
            'Console X-Frame-Options must be SAMEORIGIN')
    api_resp = request(clean_origin + READINESS_PATH, follow_redirects=False)
    require(api_resp.get('status') == HTTP_OK and api_resp.get('redirected') is False,
            'API readiness endpoint did not return an unredirected HTTP 200')
    api_hdrs = _header_map(api_resp.get('headers') or [])
    api_hsts = hsts_age(api_resp.get('headers') or [])
    require(_single_header(api_hdrs, 'x-content-type-options', 'Missing API X-Content-Type-Options') == 'nosniff',
            'API X-Content-Type-Options must be nosniff')
    require(console_hsts >= MIN_HSTS_AGE_SECONDS and api_hsts >= MIN_HSTS_AGE_SECONDS, 'HSTS max-age below 1 year')
    return {
        'origin': clean_origin,
        'consoleStatus': console_resp['status'],
        'consoleHstsMaxAge': console_hsts,
        'consoleCspPresent': True,
        'apiHstsMaxAge': api_hsts,
    }


def verify_launch_stack_security_drift(clients: DriftClients, stack_identity: str) -> dict[str, object]:
    """Execute all Launch Stack security-control drift assertions and return a structured report."""
    described = clients.aws('cloudformation', 'describe-stacks', '--stack-name', stack_identity)
    stack = one(described.get('Stacks'), 'Missing or ambiguous Launch Stack')
    summaries = resource_summaries(clients.aws, stack_identity)
    template = stack_template(clients.aws, stack_identity)
    origin = extract_frontend_origin(stack)
    return {
        'schema': SCHEMA_VERSION,
        'status': 'PASS',
        'observedAt': dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
        'stackName': stack.get('StackName', stack_identity),
        'checks': {
            'stackDrift': verify_stack_drift_in_sync(clients.aws, stack_identity, clients.wait),
            'cloudfrontHeaders': verify_cloudfront_hsts_and_csp(clients.request, origin),
            'wafManagedRules': verify_waf_managed_rules(template, stack, summaries),
            'albOriginHeader': verify_alb_origin_header_guard(template, stack, summaries),
            'privateRdsAndS3': verify_private_rds_and_s3_posture(template, stack, summaries),
        },
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Verify Launch Stack security controls and CloudFormation drift.')
    parser.add_argument('--stack-name', required=True)
    parser.add_argument('--region', default=os.environ.get('AWS_REGION', DEFAULT_REGION))
    parser.add_argument('--drift-timeout-seconds', type=float, default=DEFAULT_DRIFT_TIMEOUT_S)
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT_PATH)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    transport = _StrictHttpsTransport()
    clients = DriftClients(
        aws=AwsJsonTransport(args.region),
        request=transport,
        wait=DriftWait(timeout_s=args.drift_timeout_seconds),
    )
    try:
        report = verify_launch_stack_security_drift(clients, args.stack_name)
    except (ObservationError, ValueError, OSError) as error:
        print(f'Launch Stack security drift check failed: {error}', file=sys.stderr)
        return 1
    finally:
        close = getattr(transport, 'close', None)
        if callable(close):
            close()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(f"Launch Stack security drift: {report['status']} ({args.out})")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
