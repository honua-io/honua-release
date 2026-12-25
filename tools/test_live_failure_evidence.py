"""What is kept of an install that is about to be deleted, and what must never be."""
from __future__ import annotations

import base64
import json
import random
import string
import time
from types import SimpleNamespace

import pytest

from gate_lane_role_fake import as_gate_lane
from gate_stack_evidence import ANSWER_LIMIT, BODY_LIMIT, TEXT_LIMIT, AnswerLog, recording, redacted_text
from launch_stack_aws import AwsCommandError
import live_failure_evidence
import live_failure_stack
from runs_itself_install import InstallConfig
from tools.live_failure_fakes import CLUSTER, INSTALL_ID, SERVICE_ARN, STACK_ID, STACK_NAME, task_arn

LOG_GROUP = f'/honua/{STACK_NAME}-LaunchStack-X1/2222/server'
TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhIn0.c2lnbmF0dXJl'
ANSWERS = {
    'describe-services': {'services': [{'desiredCount': 1, 'runningCount': 1, 'roleArn': 'left out', 'deployments': [
        {'rolloutState': 'COMPLETED', 'networkConfiguration': {'subnets': ['left out']}}], 'events': [
        {'message': 'service server registered 1 targets'}]}]},
    'list-tasks': {'taskArns': [task_arn(1)]},
    'describe-tasks': {'tasks': [{'stoppedReason': 'Essential container in task exited', 'overrides': {'x': 'left out'},
                                  'containers': [{'name': 'server', 'exitCode': 137, 'image': 'left out'}]}]},
    'describe-log-streams': {'logStreams': [{'logStreamName': 'server/server/1'}]},
    'get-log-events': {'events': [
        {'timestamp': 1, 'message': '{"Message":"Operator bearer issuance is not configured","Password":"hunter2"}'},
        {'timestamp': 2, 'message': f'refused Bearer {TOKEN} from ops@example.invalid'}]},
}


def install(**refused):
    """An install as the lane role reads it; a refused operation answers AccessDenied."""
    def answer(_service, operation, *arguments):
        if operation.replace('-', '_') in refused:
            raise AwsCommandError(f'aws {operation} failed (AccessDenied)', 'AccessDenied')
        if operation != 'list-stack-resources':
            return ANSWERS[operation]
        resources = {STACK_ID: {'LaunchStack': INSTALL_ID}, INSTALL_ID: {
            'Cluster': CLUSTER, 'Service': SERVICE_ARN, 'ApplicationLogs': LOG_GROUP}}[arguments[1]]
        return {'StackResourceSummaries': [
            {'LogicalResourceId': name, 'PhysicalResourceId': value} for name, value in resources.items()]}
    return as_gate_lane(answer)


def kept(out, name):
    return json.loads((out / f'{name}.json').read_text())


def test_the_log_lines_and_service_events_are_kept_without_credentials(tmp_path):
    live_failure_evidence.collect(install(), STACK_ID, tmp_path)
    [first, second] = kept(tmp_path, 'application-log')['server/server/1']
    assert json.loads(first['line']) == {
        'Message': 'Operator bearer issuance is not configured', 'Password': '<redacted>'}
    assert second['line'].startswith('refused') and TOKEN not in second['line'] and 'ops@' not in second['line']
    [service] = kept(tmp_path, 'service')
    assert service['events'] == [{'message': 'service server registered 1 targets'}] and 'left out' not in str(service)
    assert service['deployments'] == [{'rolloutState': 'COMPLETED'}]
    assert kept(tmp_path, 'stopped-tasks') == [{
        'stoppedReason': 'Essential container in task exited', 'containers': [{'name': 'server', 'exitCode': 137}]}]


def test_a_refused_read_names_its_reason_and_costs_no_other_part(tmp_path):
    live_failure_evidence.collect(install(describe_services=True), STACK_ID, tmp_path)
    assert 'AccessDenied' in kept(tmp_path, 'service')['notCollected']
    assert kept(tmp_path, 'application-log')


def test_an_install_whose_resources_cannot_be_read_still_leaves_the_reason(tmp_path):
    live_failure_evidence.collect(install(list_stack_resources=True), STACK_ID, tmp_path)
    assert 'AccessDenied' in kept(tmp_path, 'install-resources')['notCollected']
    assert 'notCollected' in kept(tmp_path, 'application-log')


@pytest.mark.parametrize('recorded', [{}, {'name': STACK_NAME, 'id': STACK_ID}])
def test_evidence_is_collected_from_the_recorded_install_only(tmp_path, monkeypatch, recorded):
    config = InstallConfig(run_id='42', attempt='1', image='', cfn_role_arn='', admin_email='',
                           harness_dir=tmp_path, journal_dir=tmp_path / 'journal')
    if recorded:
        live_failure_stack.Journal(config.journal_dir / 'stacks.json').record('install', **recorded)
    collected = []
    monkeypatch.setattr(live_failure_stack, 'collect', lambda _aws, stack_id, _out: collected.append(stack_id))
    live_failure_stack.collect_evidence(config, as_gate_lane(lambda *_command: {'StackSummaries': []}), tmp_path)
    assert collected == ([STACK_ID] if recorded else [])


@pytest.mark.parametrize('text', [
    f'Authorization: Bearer {TOKEN}', 'X-API-Key=hnua_s3cr3t-value', 'Host=db;Password=s3cr3t-value;Port=5432',
    '{"accessToken": "s3cr3t-value"}', '{"cookies": ["s3cr3t-value"]}', r'body {\"clientSecret\":\"s3cr3t-value\"}',
    'GET /admin/auth/callback?code=s3cr3t-value&state=s3cr3t-value', 'https://user:s3cr3t-value@db.example/x',
    'postgres://u:p@s3cr3t-value@db/x', 'Authorization: ApiKey s3cr3t-value', 'Authorization: Bearer s3cr3t-value',
    'Cookie: a=b; honua_admin_session=s3cr3t-value', '{"honua_admin_session": "s3cr3t-value"}',
    '{"secret": {"value": "s3cr3t-value"}}', '{"name": "password", "value": "s3cr3t-value"}',
    'password=x.cloudfront.net!s3cr3t-value', 'token: https://a.amazonaws.com/x?y=s3cr3t-value',
    'ConnectionString=db.abc.us-east-1.rds.amazonaws.com:5432:s3cr3t-value', '{"SourceContext": "Honua.hnua_s3cr3t-value"}',
    r'x {"password":"ab\"s3cr3t-value"}', "ALTER ROLE app PASSWORD 's3cr3t-value'", 'the password is s3cr3t-value'])
def test_no_credential_survives(text):
    assert TOKEN not in redacted_text(text) and 's3cr3t-value' not in redacted_text(text)


@pytest.mark.parametrize(('text', 'kept_text'), [
    ('cannot connect: Host=database-one;Port=5432', 'cannot connect: Host=<host>;Port=5432'),
    ('Server = db1 refused', 'Server = <host> refused'),
    ('Host=10.42.11.23;Port=5432', 'Host=<address>;Port=5432'),
    ('account 1234-5678-9012 waits', 'account <redacted> waits'),
    ('on 2026-12-24, build 12345-6789-0123', 'on 2026-12-24, build 12345-6789-0123')])
def test_a_plain_host_name_and_a_dashed_account_id_are_removed(text, kept_text):
    assert redacted_text(text) == kept_text


def test_a_generated_value_is_removed_without_a_name_beside_it():
    source = random.Random(1)
    alphabet = string.ascii_letters + string.digits + '._-'
    generated = [source.randbytes(32).hex() for _ in range(200)]
    generated += [base64.b64encode(source.randbytes(32)).decode() for _ in range(200)]
    generated += [''.join(source.choices(alphabet, k=48)) for _ in range(200)]
    assert not [value for value in generated if value in redacted_text(f'got {value} here')]


def test_a_generated_value_in_a_type_name_field_is_removed():
    for value in ('Zm9vYmFy' * 6, 'Honua.QwErTyUiOpAsDfGhJkLzXcVbNmQwErTyUiOp', 'Honua.hnua_abcdefgh', 'Honua.AKIAABCDEFGHIJKLMNOP', 'Honua.eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2ln'):
        assert value not in redacted_text(json.dumps({'SourceContext': value}))
    assert 'c3' * 16 not in redacted_text(json.dumps({'CorrelationId': 'c3' * 16}))


def test_the_correlation_id_of_a_refused_answer_is_kept(tmp_path):
    log = AnswerLog(tmp_path / 'answers.json')
    correlation = '00-' + 'c3' * 16 + '-' + 'd4' * 8 + '-01'
    log.keep('mint API key', SimpleNamespace(status_code=403, text='', headers={'X-Correlation-ID': correlation}))
    assert log.answers[0]['headers'] == {'x-correlation-id': correlation}


@pytest.mark.parametrize('host', ['d1abc2def3.cloudfront.net', '10.42.11.23', 'db.abc1x2.us-east-1.rds.amazonaws.com',
                                  'ip-10-42-11-23.ec2.internal', 'gate.auth.us-east-1.amazoncognito.com'])
def test_a_generated_value_beside_a_host_is_removed(host):
    secret = 'Zk3Vq9Xw7Rt2Lm5Pb8Hd1C'
    for text in (f'GET https://{host}/share/{secret}', f'{host}={secret}', f'{secret}/{host}'):
        assert secret not in redacted_text(text) and host not in redacted_text(text)
        assert secret not in redacted_text(json.dumps({'message': text}))


def test_a_resource_name_that_holds_a_host_is_removed_whole():
    provider = 'arn:aws:iam::123456789012:oidc-provider/gate.auth.us-east-1.amazoncognito.com/pool7'
    assert redacted_text(provider) == '<redacted>'


def test_a_session_id_after_the_word_task_is_removed():
    assert 'd4' * 32 not in redacted_text('task ' + 'd4' * 32)


@pytest.mark.parametrize(('text', 'kept_text'), [
    ('{"Host": "d1abc2def3.cloudfront.net"}', '{"Host": "<public-host>"}'),
    ('{"Host": "10.42.11.23:8080"}', '{"Host": "<address>:8080"}'),
    ('{"MachineName": "ip-10-42-11-23"}', '{"MachineName": "<machine>"}'),
    ('{"NodeId": "ip-10-42-11-23.ec2.internal:7"}', '{"NodeId": "<machine>:7"}'),
    ('no answer from db.abc.us-east-1.rds.amazonaws.com:5432 (172.31.4.9)', 'no answer from <aws-host>:5432 (<address>)'),
    ('Failed to connect to 10.42.11.23.', 'Failed to connect to <address>.'),
    ('from [2600:1f18:abcd:1200::5]:443', 'from [<address>]:443'),
    ('files.s3.us-east-1.amazonaws.com and ec2-3-4-5-6.compute-1.amazonaws.com', '<aws-host> and <aws-host>'),
    ('https://gate.auth.us-east-1.amazoncognito.com/login', 'https://<sign-in-host>/login')])
def test_the_install_is_not_located_but_each_hop_stays_apart(text, kept_text):
    assert redacted_text(text) == kept_text


def test_a_huge_line_is_cut_between_words_and_costs_little():
    started = time.monotonic()
    assert redacted_text('x' * 256_000) == '<redacted>'
    secret = 's3cr3t-value'
    kept_text = redacted_text('word ' * (TEXT_LIMIT // 5 - 1) + 'key' + secret + ' tail' * 50_000)
    assert 0 < len(kept_text) <= TEXT_LIMIT and secret not in kept_text
    redacted_text('a.' * (TEXT_LIMIT // 2))
    assert time.monotonic() - started < 5


@pytest.mark.parametrize('text', [
    'Operator bearer issuance is not configured on this server.', 'image sha256:' + 'a1' * 32,
    'HTTP 503 from /api/v1/admin/auth/bearer in 12 ms', 'POST /api/v1/admin/auth/providers/oidc/authorize-url',
    'Honua.Server.Features.Admin.AdminAuthEndpoints started', 'has stopped 1 running tasks: (task ' + 'a1' * 16 + ').',
    'commit ' + 'b2' * 20, 'Authorization session is invalid or expired.', 'pulled registry/server@sha256:' + 'a1' * 32,
    'Root=1-67891233-abcdef012345678912345678', '{"traceId": "' + 'c3' * 16 + '"}',
    '{"CorrelationId": "00-' + 'c3' * 16 + '-' + 'd4' * 8 + '-01"}', '{"Version": "2026.1.0.0"}', 'listening on 0.0.0.0:8080',
    'Now listening on: http://[::]:8080', "assembly 'Npgsql, Version=9.0.3.0, Culture=neutral'", 'at 23:21:35.120', 'abc::def',
    'secretsmanager.us-east-1.amazonaws.com refused', 'ecs-tasks.amazonaws.com',
    '{"SourceContext": "Honua.Infrastructure.Authentication.AdminPermissionAuthorizationHandler"}'])
def test_the_reason_for_a_failure_stays_readable(text):
    assert redacted_text(text) == text


def answered(status, text=''):
    return SimpleNamespace(status_code=status, ok=status < 400, text=text, headers={
        'Server': 'awselb/2.0', 'Set-Cookie': 'session=1', 'Retry-After': '5'})


def test_the_suite_keeps_refused_answers_and_silence_but_not_good_ones(tmp_path):
    replies = iter([answered(200), answered(302), answered(503, 'x ' * BODY_LIMIT), ConnectionError('reset')])

    def send(_method, _url, **_options):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    log = AnswerLog(tmp_path / 'answers.json')
    sent = recording(send, log)
    assert sent('GET', 'https://a.example/ok').ok
    assert sent('GET', 'https://a.example/moved').status_code == 302
    assert sent('GET', 'https://a.example/items?token=s3cr3t').status_code == 503
    with pytest.raises(ConnectionError):
        sent('GET', 'https://a.example/items')
    [moved, refused, silent] = json.loads((tmp_path / 'answers.json').read_text())['answers']
    assert (moved['step'], moved['status']) == ('GET /moved', 302)
    assert refused == {'step': 'GET /items', 'status': 503, 'body': ('x ' * BODY_LIMIT)[:BODY_LIMIT],
                       'headers': {'server': 'awselb/2.0', 'retry-after': '5'}}
    assert silent == {'step': 'GET /items', 'status': 0, 'error': 'ConnectionError'}


def test_a_long_run_keeps_its_latest_answers_and_counts_them_all():
    log = AnswerLog()
    for number in range(ANSWER_LIMIT + 1):
        log.keep(f'call {number}', answered(503))
    assert (log.total, len(log.answers), log.answers[-1]['step']) == (ANSWER_LIMIT + 1, ANSWER_LIMIT, f'call {ANSWER_LIMIT}')


def test_the_log_of_each_case_is_kept_by_its_own_window_unless_the_suite_read_it(tmp_path):
    cases = tmp_path / 'cases'
    cases.mkdir()
    window = ['2026-12-22T00:00:00+00:00', '2026-12-22T00:20:00+00:00']
    for name, log in (('first', {'notCollected': 'AccessDenied', 'refused': True}), ('second', [])):
        (cases / f'{name}.json').write_text(json.dumps({
            'window': window, 'requests': [{'correlationId': '00-ab'}], 'sources': {'log': log}}))
    asked = []

    def account(service, operation, *arguments):
        if operation != 'filter-log-events':
            return install()(service, operation, *arguments)
        options = dict(zip(arguments[::2], arguments[1::2]))
        asked.append((int(options['--end-time']) - int(options['--start-time']), options['--filter-pattern']))
        return {'events': [{'timestamp': 1, 'logStreamName': 's', 'message': f'refused Bearer {TOKEN}'}]}

    live_failure_evidence.collect(as_gate_lane(account), STACK_ID, tmp_path / 'install')
    assert sum(milliseconds for milliseconds, _ in asked) == 2 * 20 * 60 * 1000
    assert {pattern for _, pattern in asked} >= {'"00-ab"'}
    lines = kept(tmp_path / 'install', 'log-first')['lines']
    assert lines and TOKEN not in json.dumps(lines)
    assert kept(tmp_path / 'install', 'log-second') == {'keptIn': 'second.json'}
