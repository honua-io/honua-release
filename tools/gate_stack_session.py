#!/usr/bin/env python3
"""Credentials for one installed gate stack, taken the way an operator takes them.

The stack signs in through the gate test identity provider. Its test operator signs in through the
stack's own authorization-code flow and, with the session cookie and antiforgery token the Console
uses, mints a named API key that expires within hours. An install does not issue operator bearers:
those serve a Console on another origin. The stack's sealed administrator credential is never read.

The operator's password never leaves this process except into the environment of the one command it
runs as the operator, from which the cloud credentials are removed. A minted key is masked in the job
log before it is written to the job environment file; nothing is printed or written anywhere else.
"""
from __future__ import annotations

import argparse
import datetime as dt
from dataclasses import dataclass, field
from functools import partial
from html.parser import HTMLParser
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable
from urllib.parse import parse_qs, urljoin, urlsplit

from gate_stack_evidence import AnswerLog
from gate_stacks import GATE_PREFIX, listed_gate_stacks
from live_failure_suite.waiting import Clock, Deadline
from recorded_retries import PassingRefusal, Patience, Tries

REGION = 'us-east-1'
OPERATOR_SECRET = 'honua-gate/idp/admin'
CALLBACK_SYNC_FUNCTION = 'honua-gate-reaper-callbacks'
CALLBACK_PATH = '/admin/auth/callback'
USER_AGENT = 'honua-gate-round/1'
HTTP_TIMEOUT_SECONDS = 30
CSRF_HEADER = 'X-Honua-CSRF'
UNAVAILABLE_STATUSES = (HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.GATEWAY_TIMEOUT)
SIGN_IN_PATIENCE_SECONDS = 120
SIGN_IN_RETRY_SECONDS = 10
# The function takes one call at a time, each up to a minute, and up to four installs register side by side.
CALLBACK_SYNC_PATIENCE_SECONDS = 300
CALLBACK_SYNC_RETRY_SECONDS = 10
CALLBACK_SYNC_VARIABLE = 'HONUA_GATE_CALLBACK_SYNC_FILE'
# What the command line itself would repeat: AWS throttled a call, failed on its own side, or was not reached.
PASSING_REFUSAL_RES = (
    re.compile(r'error occurred \((TooManyRequestsException|\w*Throttl\w*|RequestLimitExceeded|RequestTimeout\w*'
               r'|SlowDown|PriorRequestNotComplete)\)'),
    re.compile(r'error occurred \((50[0234]|Service(?:Unavailable)?(?:Exception)?|Internal(?:Failure|(?:Server)?Error)'
               r'(?:Exception)?|EC2UnexpectedException|ResourceNotReadyException)\)'),
    re.compile('(Could not connect to the endpoint|Connection was closed|Read timeout|Connect timeout'
               '|SSL validation failed|Failed to connect to proxy|HTTP Client raised an unhandled exception)'),
)
ANSWERS_VARIABLE = 'HONUA_GATE_ANSWERS_FILE'
SYSTEM_CLOCK = Clock()
KEY_NAME_RE = re.compile(r'^gate-[a-z0-9-]{1,100}$')
ORIGIN_RE = re.compile(r'^https://[a-z0-9.-]+$')
MAX_KEY_HOURS = 8
LIVE_STACK_STATUSES = ('CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE')


class SessionError(RuntimeError):
    """A sign-in or key step failed; the message names the step and status, never a credential."""


class CallNotTaken(PassingRefusal, SessionError):
    """AWS did not take a call now."""


class StackUnavailable(SessionError):
    """The stack did not answer, or a gateway or the server said it cannot answer now."""


@dataclass(frozen=True)
class Operator:
    username: str
    password: str
    identity_provider: str


@dataclass(frozen=True)
class StackSession:
    """One HTTP session with one stack's https origin, and the answers it did not expect."""
    session: Any
    origin: str
    answers: AnswerLog = field(default_factory=AnswerLog)

    def get(self, path: str, step: str) -> Any:
        return self._answer(step, (200,), lambda: self.session.get(self.origin + path, timeout=HTTP_TIMEOUT_SECONDS))

    def post(self, path: str, step: str, **options: Any) -> Any:
        expected = options.pop('expected', (200,))
        return self._answer(step, expected, lambda: self.session.post(
            self.origin + path, timeout=HTTP_TIMEOUT_SECONDS, **options))

    def _answer(self, step: str, expected: tuple[int, ...], send: Callable[[], Any]) -> Any:
        try:
            response = send()
        except OSError as error:
            self.answers.keep_silence(step, error)
            raise StackUnavailable(f'{step} got no answer: {type(error).__name__}') from error
        if response.status_code not in expected:
            self.answers.keep(step, response)
        if response.status_code in UNAVAILABLE_STATUSES:
            raise StackUnavailable(f'{step} returned HTTP {response.status_code}')
        return checked(response, step, expected)


class LoginForm(HTMLParser):
    """The hosted sign-in form: its action and hidden fields."""

    def __init__(self) -> None:
        super().__init__()
        self.action: str | None = None
        self.fields: dict[str, str] = {}
        self._inside = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        attributes = dict(attrs)
        if tag == 'form' and self.action is None and attributes.get('method', '').lower() == 'post':
            self.action, self._inside = attributes.get('action'), True
        elif tag == 'input' and self._inside and attributes.get('type') == 'hidden' and attributes.get('name'):
            self.fields[attributes['name']] = attributes.get('value') or ''

    def handle_endtag(self, tag: str) -> None:
        if tag == 'form':
            self._inside = False


def checked(response: Any, step: str, expected: tuple[int, ...] = (200,)) -> Any:
    if response.status_code not in expected:
        raise SessionError(f'{step} returned HTTP {response.status_code}')
    return response


def stack_origin(raw: str) -> str:
    parts = urlsplit(raw.strip())
    origin = f'{parts.scheme}://{parts.netloc}'
    if not ORIGIN_RE.fullmatch(origin) or parts.path not in ('', '/') or parts.query or parts.fragment:
        raise SessionError('the stack URL must be an https origin')
    return origin


def _authorize_url(stack: StackSession) -> tuple[str, str]:
    config = stack.get('/api/v1/admin/auth/config', 'auth config').json()
    providers = config.get('providers') or []
    if not providers:
        raise SessionError('the stack offers no sign-in provider')
    provider = providers[0]['key']
    response = stack.post(f'/api/v1/admin/auth/providers/{provider}/authorize-url', 'authorize URL', json={})
    return provider, response.json()['authorizeUrl']


def https_origin(url: str) -> str:
    parts = urlsplit(url)
    return f'{parts.scheme}://{parts.netloc}' if parts.scheme == 'https' and parts.netloc else ''


def identity_provider_origin(session: Any, authority: str) -> str:
    """Where the gate identity provider signs people in, from its own discovery document."""
    if not https_origin(authority):
        raise SessionError('the gate OIDC authority must be an https URL')
    discovery = checked(session.get(authority.rstrip('/') + '/.well-known/openid-configuration',
                                    timeout=HTTP_TIMEOUT_SECONDS), 'identity provider discovery').json()
    origin = https_origin(str(discovery.get('authorization_endpoint') or ''))
    if not origin:
        raise SessionError('the identity provider publishes no https authorization endpoint')
    return origin


def _authorization_code(stack: StackSession, authorize_url: str, operator: Operator) -> dict:
    if https_origin(authorize_url) != operator.identity_provider:
        raise SessionError('the stack sends sign-in to another identity provider')
    page = checked(stack.session.get(authorize_url, timeout=HTTP_TIMEOUT_SECONDS), 'sign-in page')
    form = LoginForm()
    form.feed(page.text)
    if not form.action:
        raise SessionError('the sign-in page has no sign-in form')
    target = urljoin(page.url, form.action)
    if https_origin(page.url) != operator.identity_provider or https_origin(target) != operator.identity_provider:
        raise SessionError('the sign-in form is not on the gate identity provider')
    login = stack.session.post(target, timeout=HTTP_TIMEOUT_SECONDS, allow_redirects=False,
                         data={**form.fields, 'username': operator.username, 'password': operator.password})
    checked(login, 'operator sign-in', (302, 303))
    callback = urlsplit(login.headers.get('Location', ''))
    if f'{callback.scheme}://{callback.netloc}' != stack.origin or callback.path != CALLBACK_PATH:
        raise SessionError('sign-in did not return to the stack callback')
    query = parse_qs(callback.query)
    if 'code' not in query or 'state' not in query:
        raise SessionError('the sign-in callback carries no authorization code')
    return {'grantType': 'authorization_code', 'code': query['code'][0], 'state': query['state'][0]}


def sign_in(stack: StackSession, operator: Operator) -> str:
    """Sign the operator in to the stack's session and return the antiforgery token its changes need."""
    provider, authorize_url = _authorize_url(stack)
    grant = _authorization_code(stack, authorize_url, operator)
    stack.post(f'/api/v1/admin/auth/providers/{provider}/token', 'code exchange', json=grant, expected=(200, 204))
    return stack.get('/api/v1/admin/auth/csrf', 'antiforgery token').json()['requestToken']


def sign_in_when_available(
        operator: Operator, open_stack: Callable[[], StackSession], clock: Clock = SYSTEM_CLOCK) -> tuple[StackSession, str]:
    """Sign in from the start, because a code works once, until the stack answers; no try starts after the patience ends."""
    deadline = Deadline.after(clock, SIGN_IN_PATIENCE_SECONDS)
    while True:
        stack = open_stack()
        try:
            return stack, sign_in(stack, operator)
        except StackUnavailable:
            if deadline.remaining() <= SIGN_IN_RETRY_SECONDS:
                raise
        clock.sleep(SIGN_IN_RETRY_SECONDS)


def mint_key(stack: StackSession, csrf: str, request: tuple[str, int]) -> tuple[str, str]:
    """Mint one key; never repeated, because a lost answer may have left an administrator key behind."""
    name, hours = request
    if not KEY_NAME_RE.fullmatch(name) or not 0 < hours <= MAX_KEY_HOURS:
        raise SessionError(f'key name must match {KEY_NAME_RE.pattern} and expire within {MAX_KEY_HOURS} hours')
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)
    body = {'name': name, 'permissions': ['admin'], 'expiresAt': expires.strftime('%Y-%m-%dT%H:%M:%SZ')}
    response = stack.post('/api/v1/admin/api-keys', 'mint API key', json=body, headers={CSRF_HEADER: csrf},
                          expected=(200, 201))
    data = response.json()['data']
    return data['apiKey']['id'], data['key']


def revoke_key(stack: StackSession, key: tuple[str, str]) -> None:
    key_id, secret = key
    stack.post(f'/api/v1/admin/api-keys/{key_id}/revoke', 'revoke API key', headers={'X-API-Key': secret},
               expected=(200, 204))


def command_data(value: str) -> str:
    """The runner percent-decodes workflow-command data, so a literal % must reach it escaped."""
    return value.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def export(variables: dict[str, str], masked: tuple[str, ...]) -> None:
    """Mask before writing: a value reaches the job environment file only after the log hides it."""
    for name, value in variables.items():
        if '\n' in value or '\r' in value:
            raise SessionError(f'{name} is not a single line')
    for name in masked:
        print(f'::add-mask::{command_data(variables[name])}', flush=True)
    with open(os.environ['GITHUB_ENV'], 'a', encoding='utf-8') as stream:
        stream.writelines(f'{name}={value}\n' for name, value in variables.items())


def aws_json(*command: str, runner: Callable[..., Any] = subprocess.run) -> dict:
    result = runner(['aws', '--region', REGION, '--output', 'json', *command],
                    capture_output=True, text=True, timeout=120, check=False)
    if result.returncode != 0:
        step = f'aws {command[0]} {command[1]} failed'
        refused = next(filter(None, (kind.search(result.stderr) for kind in PASSING_REFUSAL_RES)), None)
        raise CallNotTaken(step, refused[1]) if refused else SessionError(step)
    return json.loads(result.stdout) if result.stdout.strip() else {}


def read_operator(identity_provider: str, read: Callable[..., dict] = aws_json) -> Operator:
    secret = json.loads(read('secretsmanager', 'get-secret-value', '--secret-id', OPERATOR_SECRET)['SecretString'])
    return Operator(secret['username'], secret['password'], identity_provider)


def front_door(stack: dict) -> str | None:
    outputs = {item.get('OutputKey'): item.get('OutputValue') for item in stack.get('Outputs') or []}
    url = outputs.get('HonuaUrl') or outputs.get('ConsoleUrl') or ''
    parts = urlsplit(url)
    return f'{parts.scheme}://{parts.netloc}' if parts.scheme == 'https' else None


def is_live_front_door(stack: dict, origin: str) -> bool:
    tags = {item.get('Key'): item.get('Value') for item in stack.get('Tags') or []}
    return (stack.get('StackName', '').startswith(GATE_PREFIX) and tags.get('HonuaGate') == 'true'
            and stack.get('StackStatus') in LIVE_STACK_STATUSES and front_door(stack) == origin)


def require_gate_stack(origin: str, read: Callable[..., dict] = aws_json) -> None:
    """The operator's password goes only to the front door of a live gate stack in the gate account."""
    for summary in listed_gate_stacks(read, LIVE_STACK_STATUSES):
        described = read('cloudformation', 'describe-stacks', '--stack-name', summary['StackId'])
        if any(is_live_front_door(stack, origin) for stack in described.get('Stacks') or []):
            return
    raise SessionError('the stack URL is not the front door of a live gate stack')


def aws_json_in_one_try(*command: str) -> dict:
    """Without the command line's own retries, which leave no trace."""
    return aws_json(*command, runner=partial(subprocess.run, env={**os.environ, 'AWS_MAX_ATTEMPTS': '1'}))


def invoke_callback_sync(read: Callable[..., dict]) -> None:
    with tempfile.TemporaryDirectory() as scratch:
        result = read('lambda', 'invoke', '--function-name', CALLBACK_SYNC_FUNCTION, str(Path(scratch) / 'out'))
    if result.get('FunctionError') or result.get('StatusCode') != HTTPStatus.OK:
        raise SessionError('the gate callback sync failed')


def sync_callbacks(read: Callable[..., dict] = aws_json_in_one_try, clock: Clock = SYSTEM_CLOCK) -> None:
    kept, sync = os.environ.get(CALLBACK_SYNC_VARIABLE), Tries('The sign-in callback sync')
    try:
        sync.make(lambda: invoke_callback_sync(read),
                  Patience(clock, CALLBACK_SYNC_PATIENCE_SECONDS, CALLBACK_SYNC_RETRY_SECONDS))
    finally:
        sync.report(Path(kept) if kept else None)


def _session() -> Any:
    import requests
    session = requests.Session()
    session.headers['User-Agent'] = USER_AGENT
    return session


def gate_operator(stack_url: str) -> tuple[str, Operator]:
    origin = stack_origin(stack_url)
    require_gate_stack(origin)
    identity_provider = identity_provider_origin(_session(), os.environ.get('HONUA_GATE_OIDC_AUTHORITY', ''))
    return origin, read_operator(identity_provider)


def operator_environment(environment: dict[str, str], operator: Operator) -> dict[str, str]:
    """The command's environment: the operator's sign-in, and no cloud credentials."""
    kept = {name: value for name, value in environment.items()
            if not name.startswith(('AWS_', 'ACTIONS_ID_TOKEN_REQUEST_'))}
    return {**kept, 'HONUA_GATE_OPERATOR_USERNAME': operator.username,
            'HONUA_GATE_OPERATOR_PASSWORD': operator.password, 'HONUA_GATE_IDP_ORIGIN': operator.identity_provider}


def run_as_operator(stack_url: str, command: list[str]) -> int:
    if not command:
        raise SessionError('as-operator needs a command after --')
    _, operator = gate_operator(stack_url)
    print(f'::add-mask::{command_data(operator.password)}', flush=True)
    return subprocess.run(command, env=operator_environment(dict(os.environ), operator), check=False).returncode


def report_answers(answers: AnswerLog) -> None:
    """Show every answer the stack should not have given in the job log and summary, also when a later try succeeded."""
    for answer in answers.answers:
        print(f'::warning::{command_data(json.dumps(answer))}', flush=True)
    if answers.answers and (summary := os.environ.get('GITHUB_STEP_SUMMARY')):
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write('### Operator sign-in: answers other than success\n\n')
            stream.writelines(f"- {answer['step']}: {answer['status'] or answer['error']}\n" for answer in answers.answers)
            stream.write('\n')


def mint_operator_key(stack_url: str, request: tuple[str, int]) -> None:
    origin, operator = gate_operator(stack_url)
    kept = os.environ.get(ANSWERS_VARIABLE)
    answers = AnswerLog(Path(kept) if kept else None)
    try:
        stack, csrf = sign_in_when_available(operator, lambda: StackSession(_session(), origin, answers))
        key_id, key = mint_key(stack, csrf, request)
    finally:
        report_answers(answers)
    export({'HONUA_GATE_STACK_KEY': key, 'HONUA_GATE_STACK_KEY_ID': key_id}, ('HONUA_GATE_STACK_KEY',))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('action', choices=('sync-callbacks', 'as-operator', 'mint-key', 'revoke-key'))
    parser.add_argument('--stack-url', default=os.environ.get('HONUA_GATE_STACK_URL', ''))
    parser.add_argument('--key-name', default='')
    parser.add_argument('--hours', type=int, default=4)
    arguments = sys.argv[1:] if argv is None else argv
    split = arguments.index('--') if '--' in arguments else len(arguments)
    args, command = parser.parse_args(arguments[:split]), arguments[split + 1:]
    try:
        if args.action == 'sync-callbacks':
            sync_callbacks()
        elif args.action == 'as-operator':
            return run_as_operator(args.stack_url, command)
        elif args.action == 'mint-key':
            mint_operator_key(args.stack_url, (args.key_name, args.hours))
        else:
            revoke_key(StackSession(_session(), stack_origin(args.stack_url)),
                       (os.environ['HONUA_GATE_STACK_KEY_ID'], os.environ['HONUA_GATE_STACK_KEY']))
    except (SessionError, KeyError, ValueError, OSError) as error:
        print(f'::error::gate stack session {args.action}: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
