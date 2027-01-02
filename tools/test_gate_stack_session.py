from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gate_lane_role_fake import as_gate_lane
from gate_stack_evidence import AnswerLog
import gate_stack_session as gate
from tools.live_failure_fakes import Timeline

ORIGIN = 'https://d111.cloudfront.example'
SIGN_IN = 'https://idp.example/login?client_id=c&state=s'
LOGIN_PAGE = '''<html><body>
<form name="cognitoSignInForm" method="post" action="/login?client_id=c&amp;state=s">
<input type="hidden" name="_csrf" value="csrf-1"/><input name="username"/><input type="password" name="password"/>
</form><form method="post" action="/other"><input type="hidden" name="_csrf" value="second"/></form>
</body></html>'''
NOT_CONFIGURED = {'detail': 'Operator bearer issuance is not configured on this server.'}
OPERATOR = gate.Operator('honua-gate-admin', 'operator-password', 'https://idp.example')


class Response:
    def __init__(self, status_code, body=None, *, text='', url='', headers=None):
        self.status_code, self._body, self.text, self.url = status_code, body, text, url
        self.headers = headers or {}
        self.ok = status_code < 400
        if body is not None and not text:
            self.text = json.dumps(body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, callback=f'{ORIGIN}/admin/auth/callback?code=abc&state=xyz', overrides=None):
        self.callback, self.overrides, self.calls = callback, overrides or {}, []

    def _routes(self, method, url):
        return {
            ('GET', f'{ORIGIN}/api/v1/admin/auth/config'): Response(200, {'providers': [{'key': 'oidc'}]}),
            ('POST', f'{ORIGIN}/api/v1/admin/auth/providers/oidc/authorize-url'): Response(200, {'authorizeUrl': SIGN_IN}),
            ('GET', SIGN_IN): Response(200, text=LOGIN_PAGE, url=SIGN_IN),
            ('POST', 'https://idp.example/login?client_id=c&state=s'): Response(302, headers={'Location': self.callback}),
            ('POST', f'{ORIGIN}/api/v1/admin/auth/providers/oidc/token'): Response(204),
            ('GET', f'{ORIGIN}/api/v1/admin/auth/csrf'): Response(200, {'requestToken': 'csrf-token'}),
            ('POST', f'{ORIGIN}/api/v1/admin/auth/bearer'): Response(503, NOT_CONFIGURED),
            ('POST', f'{ORIGIN}/api/v1/admin/api-keys'): Response(201, {'data': {'apiKey': {'id': 'k1'}, 'key': 'hk_secret'}}),
            ('POST', f'{ORIGIN}/api/v1/admin/api-keys/k1/revoke'): Response(200),
        }[(method, url)]

    def _call(self, method, url, **options):
        self.calls.append((method, url, options))
        return self.overrides.get((method, url)) or self._routes(method, url)

    def get(self, url, **options):
        return self._call('GET', url, **options)

    def post(self, url, **options):
        return self._call('POST', url, **options)


def test_operator_signs_in_through_the_code_flow_and_mints_an_expiring_admin_key():
    session = FakeSession()
    stack = gate.StackSession(session, ORIGIN)
    csrf = gate.sign_in(stack, OPERATOR)
    key_id, key = gate.mint_key(stack, csrf, ('gate-123-live', 4))
    assert (csrf, key_id, key) == ('csrf-token', 'k1', 'hk_secret')
    login = next(options for method, url, options in session.calls
                 if method == 'POST' and url.startswith('https://idp.example/login'))
    assert login['data'] == {'_csrf': 'csrf-1', 'username': 'honua-gate-admin', 'password': 'operator-password'}
    assert login['allow_redirects'] is False
    exchange = next(options for _, url, options in session.calls if url.endswith('/token'))
    assert exchange['json'] == {'grantType': 'authorization_code', 'code': 'abc', 'state': 'xyz'}
    minted = session.calls[-1][2]
    assert minted['headers'] == {'X-Honua-CSRF': 'csrf-token'}
    assert minted['json']['permissions'] == ['admin'] and minted['json']['expiresAt'].endswith('Z')


def test_a_callback_to_another_origin_is_refused():
    session = FakeSession(callback='https://elsewhere.example/admin/auth/callback?code=abc&state=xyz')
    with pytest.raises(gate.SessionError, match='stack callback'):
        gate.sign_in(gate.StackSession(session, ORIGIN), OPERATOR)


def test_a_failed_step_names_the_step_and_status_only():
    session = FakeSession(overrides={('GET', f'{ORIGIN}/api/v1/admin/auth/csrf'): Response(403)})
    with pytest.raises(gate.SessionError) as error:
        gate.sign_in(gate.StackSession(session, ORIGIN), OPERATOR)
    assert str(error.value) == 'antiforgery token returned HTTP 403'
    assert 'operator-password' not in str(error.value)


@pytest.mark.parametrize('request_', [('admin', 4), ('gate-123', 0), ('gate-123', 9), ('gate-UPPER', 1)])
def test_keys_are_named_for_the_gate_and_expire_within_hours(request_):
    with pytest.raises(gate.SessionError):
        gate.mint_key(gate.StackSession(FakeSession(), ORIGIN), 'csrf-token', request_)


@pytest.mark.parametrize('url', ['http://d111.cloudfront.example', f'{ORIGIN}/console/', f'{ORIGIN}?x=1'])
def test_the_stack_url_must_be_an_https_origin(url):
    with pytest.raises(gate.SessionError):
        gate.stack_origin(url)


def test_revoke_uses_the_key_itself():
    session = FakeSession()
    gate.revoke_key(gate.StackSession(session, ORIGIN), ('k1', 'hk_secret'))
    assert session.calls == [('POST', f'{ORIGIN}/api/v1/admin/api-keys/k1/revoke',
                              {'timeout': gate.HTTP_TIMEOUT_SECONDS, 'headers': {'X-API-Key': 'hk_secret'}})]


def test_export_masks_before_writing_the_job_environment(tmp_path, monkeypatch, capsys):
    env_file = tmp_path / 'env'
    monkeypatch.setenv('GITHUB_ENV', str(env_file))
    gate.export({'HONUA_GATE_STACK_KEY': 'hk_secret', 'HONUA_GATE_STACK_KEY_ID': 'k1'}, ('HONUA_GATE_STACK_KEY',))
    assert capsys.readouterr().out == '::add-mask::hk_secret\n'
    assert env_file.read_text() == 'HONUA_GATE_STACK_KEY=hk_secret\nHONUA_GATE_STACK_KEY_ID=k1\n'


def test_export_refuses_a_multiline_value(tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_ENV', str(tmp_path / 'env'))
    with pytest.raises(gate.SessionError):
        gate.export({'HONUA_GATE_OPERATOR_PASSWORD': 'a\nb'}, ('HONUA_GATE_OPERATOR_PASSWORD',))


def test_operator_comes_from_the_gate_identity_secret_only():
    calls = []

    def read(*command):
        calls.append(command)
        return {'SecretString': json.dumps({'username': 'honua-gate-admin', 'password': 'p'})}

    assert gate.read_operator('https://idp.example', as_gate_lane(read)) == gate.Operator('honua-gate-admin', 'p', 'https://idp.example')
    assert calls == [('secretsmanager', 'get-secret-value', '--secret-id', 'honua-gate/idp/admin')]


@pytest.mark.parametrize('result', [{'StatusCode': 200, 'FunctionError': 'Unhandled'}, {'StatusCode': 500}])
def test_callback_sync_failure_is_an_error(result):
    with pytest.raises(gate.SessionError):
        gate.sync_callbacks(lambda *command: result)


def refused_call(reason):
    return lambda *_args, **_options: SimpleNamespace(returncode=254, stdout='', stderr=reason)


@pytest.fixture
def sync_record(tmp_path, monkeypatch):
    monkeypatch.setenv(gate.CALLBACK_SYNC_VARIABLE, str(tmp_path / 'report' / 'sync.json'))
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(tmp_path / 'summary.md'))
    return lambda: json.loads((tmp_path / 'report' / 'sync.json').read_text(encoding='utf-8'))


def test_callback_sync_that_waited_for_another_install_says_so_in_log_summary_and_report(sync_record, tmp_path, capsys):
    time, calls = Timeline(), []

    def read(*command):
        calls.append(command)
        if len(calls) < 3:
            return gate.aws_json(*command, runner=refused_call(service_error('TooManyRequestsException')))
        return {'StatusCode': 200}

    gate.sync_callbacks(read, time.clock())
    assert sync_record() == {
        'what': 'The sign-in callback sync', 'tries': 3, 'seconds': 20.0,
        'refusals': ['TooManyRequestsException'] * 2, 'succeeded': True}
    said = 'worked after 20 seconds, tries: 3; refused: TooManyRequestsException, TooManyRequestsException'
    assert said in (tmp_path / 'summary.md').read_text(encoding='utf-8')
    assert capsys.readouterr().out.startswith('::warning::')


def test_callback_sync_that_works_at_once_is_on_record_without_a_warning(sync_record, tmp_path, capsys):
    gate.sync_callbacks(lambda *_command: {'StatusCode': 200}, Timeline().clock())
    assert sync_record() == {
        'what': 'The sign-in callback sync', 'tries': 1, 'seconds': 0.0, 'refusals': [], 'succeeded': True}
    assert '::warning::' not in capsys.readouterr().out and not (tmp_path / 'summary.md').exists()


def test_callback_sync_leaves_no_retry_to_the_command_line(monkeypatch):
    seen = []

    def run(_command, **options):
        seen.append(options['env'])
        return SimpleNamespace(returncode=0, stdout='{"StatusCode": 200}', stderr='')

    monkeypatch.setattr(gate.subprocess, 'run', run)
    gate.sync_callbacks()
    assert [environment['AWS_MAX_ATTEMPTS'] for environment in seen] == ['1'] and 'PATH' in seen[0]


def service_error(code):
    return f'An error occurred ({code}) when calling the Invoke operation (reached max retries: 0): x'


PASSING = {code: service_error(code) for code in (
    'TooManyRequestsException', 'Throttling', 'ThrottlingException', 'EC2ThrottledException', 'RequestLimitExceeded',
    'RequestTimeout', '500', '502', '503', '504', 'ServiceException', 'ServiceUnavailable',
    'ServiceUnavailableException', 'InternalFailure', 'InternalServerError', 'EC2UnexpectedException')}
UNREACHED = {
    'Could not connect to the endpoint': 'Could not connect to the endpoint URL: "https://x/"',
    'Connection was closed': 'Connection was closed before we received a valid response from "https://x/"',
    'Read timeout': 'Read timeout on endpoint URL: "https://x/"',
    'Connect timeout': 'Connect timeout on endpoint URL: "https://x/"',
    'SSL validation failed': 'SSL validation failed for https://x/ EOF occurred in violation of protocol'}


@pytest.mark.parametrize('reason, said', {**PASSING, **UNREACHED}.items())
def test_callback_sync_repeats_and_counts_what_the_command_line_would_repeat(sync_record, reason, said):
    answers = iter([refused_call(said), refused_call(said)])

    def read(*command):
        refusal = next(answers, None)
        return gate.aws_json(*command, runner=refusal) if refusal else {'StatusCode': 200}

    gate.sync_callbacks(read, Timeline().clock())
    record = sync_record()
    assert (record['tries'], record['refusals'], record['seconds']) == (3, [reason] * 2, 20.0)


@pytest.mark.parametrize('reason, tries', [
    (service_error('TooManyRequestsException'), 30), (service_error('AccessDeniedException'), 1),
    (service_error('ResourceNotFoundException'), 1), (service_error('ExpiredTokenException'), 1),
    (service_error('InvalidParameterValueException'), 1)])
def test_callback_sync_gives_up_on_a_function_that_stays_busy_and_at_once_on_another_refusal(
        sync_record, reason, tries):
    time, calls = Timeline(), []

    def read(*command):
        calls.append(command)
        return gate.aws_json(*command, runner=refused_call(reason))

    with pytest.raises(gate.SessionError, match='aws lambda invoke failed'):
        gate.sync_callbacks(read, time.clock())
    record = sync_record()
    assert len(calls) == record['tries'] == tries and not record['succeeded']


def gate_stack(**changes):
    stack = {'StackName': 'honua-gate-ls-1-1', 'StackId': 'honua-gate-ls-1-1', 'StackStatus': 'CREATE_COMPLETE',
             'Tags': [{'Key': 'HonuaGate', 'Value': 'true'}],
             'Outputs': [{'OutputKey': 'HonuaUrl', 'OutputValue': f'{ORIGIN}/console/'}]}
    return {**stack, **changes}


def account_with(*stacks):
    """An account whose list and descriptions both hold these stacks, as the lane role reads it."""
    def read(_service, operation, *arguments):
        if operation == 'list-stacks':
            return {'StackSummaries': [{key: stack[key] for key in ('StackName', 'StackId', 'StackStatus')}
                                       for stack in stacks]}
        return {'Stacks': [stack for stack in stacks if stack['StackId'] == arguments[1]]}
    return as_gate_lane(read)


TOKEN_URL = ('POST', f'{ORIGIN}/api/v1/admin/auth/providers/oidc/token')
UNAVAILABLE = Response(503, {'detail': 'starting'}, headers={'Server': 'Kestrel', 'Set-Cookie': 'session=1'})


def sign_in_with(sessions, answers):
    """Sign in while the stack opens these sessions in turn; the time it took comes back with the token."""
    time, opened = Timeline(), iter(sessions)
    try:
        _, csrf = gate.sign_in_when_available(
            OPERATOR, lambda: gate.StackSession(next(opened), ORIGIN, answers), time.clock())
    except gate.SessionError as error:
        return error, time.now
    return csrf, time.now


def test_sign_in_starts_again_while_the_stack_is_unavailable_and_keeps_what_it_saw(tmp_path):
    kept = tmp_path / 'report' / 'answers.json'
    refused, silent = FakeSession(overrides={TOKEN_URL: UNAVAILABLE}), FakeSession()
    silent.get = lambda _url, **_options: (_ for _ in ()).throw(ConnectionError('reset'))
    csrf, seconds = sign_in_with([refused, silent, FakeSession()], AnswerLog(kept))
    assert (csrf, seconds) == ('csrf-token', 2 * gate.SIGN_IN_RETRY_SECONDS)
    report = json.loads(kept.read_text())
    assert report['total'] == 2
    assert report['answers'] == [
        {'step': 'code exchange', 'status': 503, 'headers': {'server': 'Kestrel'}, 'body': '{"detail": "starting"}'},
        {'step': 'auth config', 'status': 0, 'error': 'ConnectionError'}]


def test_a_stack_that_stays_unavailable_fails_within_the_patience():
    answers = AnswerLog()
    error, seconds = sign_in_with(iter(lambda: FakeSession(overrides={TOKEN_URL: UNAVAILABLE}), None), answers)
    assert str(error) == 'code exchange returned HTTP 503'
    assert 0 < seconds <= gate.SIGN_IN_PATIENCE_SECONDS
    assert answers.total == seconds / gate.SIGN_IN_RETRY_SECONDS + 1


def test_a_refusal_that_waiting_cannot_change_is_not_retried():
    error, seconds = sign_in_with([FakeSession(overrides={TOKEN_URL: Response(400)})], AnswerLog())
    assert (str(error), seconds) == ('code exchange returned HTTP 400', 0)


def test_minting_is_not_repeated_after_an_unavailable_answer():
    session = FakeSession(overrides={('POST', f'{ORIGIN}/api/v1/admin/api-keys'): UNAVAILABLE})
    with pytest.raises(gate.StackUnavailable):
        gate.mint_key(gate.StackSession(session, ORIGIN), 'csrf-token', ('gate-123', 1))
    assert len(session.calls) == 1


def test_a_failed_mint_shows_the_answer_and_exports_no_key(tmp_path, monkeypatch, capsys):
    refusal = ('POST', f'{ORIGIN}/api/v1/admin/api-keys')
    monkeypatch.setenv('GITHUB_ENV', str(tmp_path / 'env'))
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(tmp_path / 'summary.md'))
    monkeypatch.setenv(gate.ANSWERS_VARIABLE, str(tmp_path / 'answers.json'))
    monkeypatch.setattr(gate, 'gate_operator', lambda _url: (ORIGIN, OPERATOR))
    monkeypatch.setattr(gate, '_session', lambda: FakeSession(overrides={refusal: Response(503, NOT_CONFIGURED)}))
    assert gate.main(['mint-key', '--stack-url', ORIGIN, '--key-name', 'gate-123']) == 1
    assert NOT_CONFIGURED['detail'] in capsys.readouterr().out
    assert NOT_CONFIGURED['detail'] in (tmp_path / 'answers.json').read_text()
    assert '- mint API key: 503\n' in (tmp_path / 'summary.md').read_text()
    assert not (tmp_path / 'env').exists()


def test_the_operator_signs_in_only_to_a_live_gate_stack_front_door():
    gate.require_gate_stack(ORIGIN, account_with(gate_stack(StackId='honua-gate-other', Outputs=[]), gate_stack()))


@pytest.mark.parametrize('stack', [
    gate_stack(StackName='customer-stack'),
    gate_stack(Tags=[]),
    gate_stack(StackStatus='DELETE_IN_PROGRESS'),
    gate_stack(Outputs=[{'OutputKey': 'HonuaUrl', 'OutputValue': 'https://elsewhere.example/'}]),
])
def test_a_url_that_is_not_a_live_gate_stack_gets_no_password(stack):
    with pytest.raises(gate.SessionError):
        gate.require_gate_stack(ORIGIN, account_with(stack))


def test_a_sign_in_form_that_posts_to_another_host_gets_no_password():
    page = LOGIN_PAGE.replace('action="/login?client_id=c&amp;state=s"', 'action="https://collector.example/login"')
    session = FakeSession(overrides={('GET', SIGN_IN): Response(200, text=page, url=SIGN_IN)})
    with pytest.raises(gate.SessionError):
        gate.sign_in(gate.StackSession(session, ORIGIN), OPERATOR)
    assert not [call for call in session.calls if 'collector.example' in call[1]]


def test_the_stack_cannot_send_the_operator_to_another_identity_provider():
    elsewhere = 'https://collector.example/login?client_id=c'
    session = FakeSession(overrides={
        ('POST', f'{ORIGIN}/api/v1/admin/auth/providers/oidc/authorize-url'): Response(200, {'authorizeUrl': elsewhere})})
    with pytest.raises(gate.SessionError):
        gate.sign_in(gate.StackSession(session, ORIGIN), OPERATOR)
    assert not [call for call in session.calls if 'collector.example' in call[1]]


def test_the_identity_provider_origin_comes_from_its_discovery_document():
    authority = 'https://issuer.example/pool'
    discovery = Response(200, {'authorization_endpoint': 'https://idp.example/oauth2/authorize'})
    session = FakeSession(overrides={('GET', f'{authority}/.well-known/openid-configuration'): discovery})
    assert gate.identity_provider_origin(session, authority) == 'https://idp.example'
    with pytest.raises(gate.SessionError):
        gate.identity_provider_origin(session, 'http://issuer.example/pool')


def test_a_multiline_secret_is_refused_before_anything_is_printed(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_ENV', str(tmp_path / 'env'))
    with pytest.raises(gate.SessionError):
        gate.export({'HONUA_GATE_OPERATOR_PASSWORD': 'first\nsecond'}, ('HONUA_GATE_OPERATOR_PASSWORD',))
    assert capsys.readouterr().out == '' and not (tmp_path / 'env').exists()


def test_a_mask_registers_the_literal_value(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_ENV', str(tmp_path / 'env'))
    gate.export({'HONUA_GATE_STACK_KEY': 'a%0Ab'}, ('HONUA_GATE_STACK_KEY',))
    assert capsys.readouterr().out == '::add-mask::a%250Ab\n'
    assert (tmp_path / 'env').read_text() == 'HONUA_GATE_STACK_KEY=a%0Ab\n'


def test_the_operator_command_gets_the_sign_in_and_no_cloud_credentials():
    environment = {
        'PATH': '/bin',
        'AWS_ACCESS_KEY_ID': 'a',
        'AWS_SECRET_ACCESS_KEY': 's',
        'AWS_SESSION_TOKEN': 't',
        'ACTIONS_ID_TOKEN_REQUEST_URL': 'https://oidc.example/token',
        'ACTIONS_ID_TOKEN_REQUEST_TOKEN': 'oidc-token',
        'HONUA_GATE_STACK_URL': ORIGIN,
    }
    command = gate.operator_environment(environment, OPERATOR)
    assert not [name for name in command if name.startswith(('AWS_', 'ACTIONS_ID_TOKEN_REQUEST_'))]
    assert command['HONUA_GATE_OPERATOR_PASSWORD'] == 'operator-password'
    assert command['HONUA_GATE_IDP_ORIGIN'] == 'https://idp.example' and command['PATH'] == '/bin'
