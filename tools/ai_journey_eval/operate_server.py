"""One disposable Honua server and PostGIS database per trial, from published images on the local Docker engine."""
from __future__ import annotations

import base64
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import http.cookiejar
import json
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from types import MappingProxyType
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, HTTPSHandler, Request, build_opener
import uuid

from ai_journey_eval.mcp_gateway import USER_AGENT, response_messages

RELEASE_HOST = 'api.github.com'
RELEASE_PATH = 'repos/honua-io/honua-server/releases/latest'
POSTGIS_IMAGE = 'postgis/postgis:17-3.5'
DATABASE = 'honua'
DATA_DIRECTORY = '/pgdata'
HTTPS_PORT = 8443
START_TIMEOUT_SECONDS = 180
PAGE_SIZE = 100
REQUEST_TIMEOUT_SECONDS = 60
SERVER_PORTS = range(20000, 32000)
NAME_PREFIX = 'honua-journey'
UNROUTED_NETWORK = 11
NETWORK_ATTEMPTS = 5


def _docker(*arguments: str, stdin: str | None = None) -> str:
    completed = subprocess.run(['docker', *arguments], input=stdin, capture_output=True, text=True)
    if completed.returncode:
        raise RuntimeError(f'docker {arguments[0]} failed: {completed.stderr.strip()[-400:]}')
    return completed.stdout.strip()


def _create_network(name: str) -> None:
    """The server refuses to contact private addresses for its release check, so the network uses a block that is not
    reserved as private and that this host has no other route to."""
    for _ in range(NETWORK_ATTEMPTS):
        block = secrets.randbelow(1 << 20) << 4
        address = f'{UNROUTED_NETWORK}.{block >> 16}.{block >> 8 & 255}.{block & 255}/28'
        created = subprocess.run(['docker', 'network', 'create', '--subnet', address, name],
                                 capture_output=True, text=True)
        if created.returncode == 0:
            return
    raise RuntimeError(f'no free network: {created.stderr.strip()[-300:]}')


def _free_port() -> int:
    """Below the range the system hands to outgoing connections, which could take the port before the container does."""
    while True:
        port = secrets.choice(SERVER_PORTS)
        try:
            with socket.create_server(('127.0.0.1', port)):
                return port
        except OSError as refused:
            if refused.errno != errno.EADDRINUSE:
                raise


def _wait_until(ready, what: str) -> None:
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while not ready():
        if time.monotonic() > deadline:
            raise RuntimeError(f'{what} did not start in {START_TIMEOUT_SECONDS} s')
        time.sleep(0.3)


class ApiRefusal(RuntimeError):
    """The server refused a request the harness needs. `status` is the HTTP status, if that was what refused it."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class Client:
    """JSON over HTTPS, as an API key or as a signed-in person."""

    def __init__(self, base: str, context: ssl.SSLContext, api_key: str | None = None) -> None:
        self.base, self.headers = base, {'X-API-Key': api_key} if api_key else {}
        self._opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()), HTTPSHandler(context=context))

    def exchange(self, method: str, path: str, body: object = None,
                 headers: dict[str, str] | None = None) -> tuple[Mapping[str, str], bytes]:
        content = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        request = Request(self.base + path, data=content, method=method,
                          headers={'Content-Type': 'application/json', 'User-Agent': USER_AGENT, **self.headers, **(headers or {})})
        try:
            with self._opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                return response.headers, response.read()
        except HTTPError as refused:
            raise ApiRefusal(f'{method} {path}: {refused.code} {refused.read()[:400]!r}', refused.code) from None

    def send(self, method: str, path: str, body: object = None, headers: dict[str, str] | None = None):
        _, text = self.exchange(method, path, body, headers)
        document = json.loads(text) if text else {}
        return document['data'] if isinstance(document, dict) and 'data' in document else document

    def get(self, path: str):
        return self.send('GET', path)

    def every_item(self, path: str) -> list[dict]:
        """All pages of a list that says how long it is."""
        separator, items = '&' if '?' in path else '?', []
        while True:
            page = self.get(f'{path}{separator}page={len(items) // PAGE_SIZE + 1}&pageSize={PAGE_SIZE}')
            items += page['items']
            if len(items) >= page['total']:
                return items
            if len(page['items']) < PAGE_SIZE:
                raise RuntimeError(f'{path} changed while it was read')

    def every_item_by_offset(self, path: str) -> list[dict]:
        """All of a list that does not say how long it is."""
        items, page = [], None
        while page is None or len(page) == PAGE_SIZE:
            page = self.get(f'{path}?limit={PAGE_SIZE}&offset={len(items)}')['items']
            items += page
        return items

    def upload(self, path: str, fields: dict[str, str], file: tuple[str, bytes]):
        boundary, (name, content) = uuid.uuid4().hex, file
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode()
                 for field, value in fields.items()]
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n\r\n'.encode()
                     + content + f'\r\n--{boundary}--\r\n'.encode())
        return self.send('POST', path, b''.join(parts), {'Content-Type': f'multipart/form-data; boundary={boundary}'})


class McpClient(Client):
    """Calls tools the way an agent does, for state only an agent's call can create."""

    def call(self, tool: str, arguments: dict) -> dict:
        greeting = {'protocolVersion': '2025-06-18', 'capabilities': {},
                    'clientInfo': {'name': 'journey-seed', 'version': '1'}}
        accept = {'Accept': 'application/json, text/event-stream'}
        headers, _ = self._rpc('initialize', greeting, accept)
        session = accept | {'Mcp-Session-Id': headers['Mcp-Session-Id']}
        headers, answer = self._rpc('tools/call', {'name': tool, 'arguments': arguments}, session)
        content = response_messages(headers['Content-Type'], answer)[-1].get('result', {}).get('structuredContent')
        if not content or content.get('status') == 'error':
            raise ApiRefusal(f'{tool}: {answer[:400]!r}')
        return content

    def _rpc(self, method: str, params: dict, headers: dict[str, str]) -> tuple[Mapping[str, str], bytes]:
        return self.exchange('POST', '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}, headers)


class Person(Client):
    """The operator, signed in with a password in a browser session: the only identity that can approve."""

    def __init__(self, base: str, context: ssl.SSLContext, password: str) -> None:
        super().__init__(base, context)
        self.send('POST', '/api/v1/admin/auth/session', {'password': password}, self._csrf())

    def _csrf(self) -> dict[str, str]:
        return {'X-Honua-CSRF': self.get('/api/v1/admin/auth/csrf')['requestToken']}

    def approve(self, proposal: str) -> None:
        self._decide(proposal, 'approve', {})

    def reject(self, proposal: str, reason: str) -> None:
        self._decide(proposal, 'reject', {'reason': reason})

    def _decide(self, proposal: str, decision: str, body: dict) -> None:
        path = f'/api/v1/admin/proposals/{proposal}'
        capability = self.get(f'{path}/approval-review')['review']['capability']
        self.send('POST', f'{path}/{decision}', body, self._csrf() | {'X-Honua-Approval-Capability': capability})


@dataclass(frozen=True)
class RunningServer:
    base: str
    context: ssl.SSLContext
    admin: Client
    admin_password: str
    container: str
    database_container: str

    def sign_in(self) -> Person:
        return Person(self.base, self.context, self.admin_password)

    def sql(self, statement: str) -> str:
        return _docker('exec', '-i', self.database_container, 'psql', '-U', DATABASE, '-d', DATABASE, '-v',
                       'ON_ERROR_STOP=1', '-qAt', stdin=statement)

    def try_keys_from_elsewhere(self, attempts: int) -> None:
        """Bad API keys from another address: failed sign-ins are counted, and refused, per source address."""
        request = (r'GET /api/v1/admin/services HTTP/1.1\r\nHost: localhost\r\nX-API-Key: hnua_guess%s\r\n'
                   r'Connection: close\r\n\r\n')
        script = (f"for n in $(seq {attempts}); do printf '{request}' $n | "
                  f'openssl s_client -quiet -connect {self.container}:{HTTPS_PORT} >/dev/null 2>&1; done')
        _docker('exec', self.database_container, 'bash', '-c', script)

    def hold_lock(self, table: str) -> None:
        """Another database session keeps `table` to itself, so whatever reads it waits."""
        _docker('exec', '-d', self.database_container, 'psql', '-U', DATABASE, '-d', DATABASE, '-c',
                f'BEGIN; LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(86400);')


class ServerFactory:
    """Starts servers from one image. Migrations run once: later trials start from a stopped copy of that database."""

    def __init__(self, image: str) -> None:
        self.digest = _docker('image', 'inspect', '--format', '{{.Id}}', image)
        self.database_image = f'{NAME_PREFIX}-db:{self.digest.removeprefix("sha256:")[:12]}'
        self._preparing = threading.Lock()
        self._tls_directory = tempfile.TemporaryDirectory(prefix=f'{NAME_PREFIX}-tls-')
        self._tls = Path(self._tls_directory.name)
        self._write_shared_files()
        self.context = ssl.create_default_context(cafile=str(self._tls / 'certificate.pem'))

    def _write_shared_files(self) -> None:
        """The certificate every server presents, and the answer to its release check, readable in the containers."""
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '30', '-subj',
                        '/CN=localhost', '-addext', f'subjectAltName=DNS:localhost,DNS:{RELEASE_HOST}',
                        '-keyout', self._tls / 'key.pem',
                        '-out', self._tls / 'certificate.pem'], check=True, capture_output=True)
        no_release = self._tls / RELEASE_PATH
        no_release.parent.mkdir(parents=True)
        no_release.write_bytes(b'HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
        self._tls.chmod(0o755)
        for path in self._tls.rglob('*'):
            path.chmod(0o755 if path.is_dir() else 0o644)

    def _prepare(self) -> None:
        """Migrate an empty database once. A server that restarts over saved credentials needs a managed key ring,
        so the copy is taken before anything is stored."""
        if _docker('images', '-q', self.database_image):
            return
        with self._containers(POSTGIS_IMAGE) as (_, database):
            _docker('exec', '-u', 'postgres', database, 'pg_ctl', '-D', DATA_DIRECTORY, '-m', 'fast', '-W', 'stop')
            _docker('wait', database)
            _docker('commit', database, self.database_image)

    @contextmanager
    def running(self, settings: Mapping[str, str] | None = None) -> Iterator[RunningServer]:
        with self._preparing:
            self._prepare()
        with self._containers(self.database_image, settings or {}) as (server, _):
            yield server

    @contextmanager
    def _containers(self, database_image: str,
                    settings: Mapping[str, str] = MappingProxyType({})) -> Iterator[tuple[RunningServer, str]]:
        name = f'{NAME_PREFIX}-{secrets.token_hex(5)}'
        database, password, admin_password = f'{name}-db', secrets.token_hex(16), secrets.token_urlsafe(24)
        _create_network(name)
        try:
            self._start_database(name, database, database_image)
            _docker('exec', '-i', database, 'psql', '-U', DATABASE, '-d', DATABASE, '-q',
                    stdin=f"ALTER USER {DATABASE} PASSWORD '{password}'")
            self._answer_release_check(name)
            base = self._start_server(name, {
                'ConnectionStrings__DefaultConnection':
                    f'Host={database};Database={DATABASE};Username={DATABASE};Password={password}',
                'HONUA_ADMIN_PASSWORD': admin_password, **settings})
            admin = Client(base, self.context, admin_password)
            yield RunningServer(base, self.context, admin, admin_password, name, database), database
        finally:
            subprocess.run(['docker', 'rm', '-f', '-v', name, database, f'{name}-releases'], capture_output=True)
            subprocess.run(['docker', 'network', 'rm', name], capture_output=True)

    def _answer_release_check(self, network: str) -> None:
        """The server asks a public site for newer releases. Many trials from one address exceed that site's limit,
        which the server reports as a failed health check, so each network answers it: no newer release."""
        _docker('run', '-d', '--name', f'{network}-releases', '--network', network, '--network-alias', RELEASE_HOST,
                '-v', f'{self._tls}:/tls:ro', '-w', '/tls', '--entrypoint', 'openssl', POSTGIS_IMAGE, 's_server',
                '-HTTP', '-quiet', '-accept', '443', '-cert', 'certificate.pem', '-key', 'key.pem')

    @staticmethod
    def _start_database(network: str, name: str, image: str) -> None:
        _docker('run', '-d', '--name', name, '--network', network, '-e', f'POSTGRES_DB={DATABASE}', '-e',
                f'POSTGRES_USER={DATABASE}', '-e', f'POSTGRES_PASSWORD={secrets.token_hex(16)}', '-e',
                f'PGDATA={DATA_DIRECTORY}', image)
        serving = ('test "$(head -n 1 ' + DATA_DIRECTORY + '/postmaster.pid)" = 1 && '
                   f'pg_isready -U {DATABASE} -d {DATABASE}')
        _wait_until(lambda: subprocess.run(['docker', 'exec', name, 'sh', '-c', serving],
                                           capture_output=True).returncode == 0, 'the database')

    def _start_server(self, name: str, own_settings: Mapping[str, str]) -> str:
        base = f'https://localhost:{_free_port()}'
        settings = {
            'PUBLIC_BASE_URL': base,
            'ASPNETCORE_ENVIRONMENT': 'Development',
            'Licensing__DevGrantEdition': 'Pro',
            'AuditLog__ChainVerification__Key': base64.b64encode(secrets.token_bytes(32)).decode(),
            # As on a customer install: alerts are on. Nothing a task seeds is critical, so none is sent.
            'Alerts__Ops__Enabled': 'true', 'Alerts__Ops__Channels__0': 'webhook',
            'Alerts__Ops__MinSeverity': 'Critical',
            # The policy of a customer install: administrative keys may act, every other caller is denied.
            'Operations__Policy__Enabled': 'true', 'Operations__Policy__DefaultDecision': 'Deny',
            **{f'Operations__Policy__Rules__{number}__{name}': value
               for number, role in enumerate(('admin', 'scoped-admin-key'))
               for name, value in (('OperationId', '*'), ('Role', role), ('Decision', 'Allow'))},
            'SSL_CERT_FILE': '/tls/certificate.pem',
            'FileStorage__Provider': 'Local', 'FileStorage__LocalStorage__BasePath': '/tmp/storage',
            'Kestrel__Endpoints__Https__Url': f'https://+:{HTTPS_PORT}',
            'Kestrel__Endpoints__Https__Certificate__Path': '/tls/certificate.pem',
            'Kestrel__Endpoints__Https__Certificate__KeyPath': '/tls/key.pem',
            'HostValidation__AllowedHosts__0': 'localhost',
            **own_settings}
        port = base.rsplit(':', 1)[1]
        _docker('run', '-d', '--name', name, '--network', name, '-p', f'127.0.0.1:{port}:{HTTPS_PORT}',
                '-v', f'{self._tls}:/tls:ro',
                *(argument for item in settings.items() for argument in ('-e', '='.join(item))), self.digest)
        _wait_until(lambda: self._answers(name, base), 'the server')
        return base

    def _answers(self, name: str, base: str) -> bool:
        if _docker('inspect', '--format', '{{.State.Running}}', name) != 'true':
            log = subprocess.run(['docker', 'logs', '--tail', '40', name], capture_output=True, text=True)
            raise RuntimeError(f'the server stopped: {(log.stdout + log.stderr)[-1500:]}')
        try:
            Client(base, self.context).send('GET', '/healthz/ready')
        except json.JSONDecodeError:
            return True
        except (ApiRefusal, URLError, OSError):
            return False
        return True
