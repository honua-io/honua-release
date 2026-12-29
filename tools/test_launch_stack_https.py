"""Fault tests for effective frontend HSTS and served Console observations; no network access."""
import copy
import hashlib
import io
import json
import zipfile

import pytest

import launch_stack_https as https_probe
from launch_stack_https import HttpsObservationError, observe_hardened_https, observe_https
import round_receipts as rounds
from test_installer_package import SERVER_DIGEST, published_template


POLICY = 'max-age=31536000; includeSubDomains; preload'
ORIGIN = 'https://qualification.example.test'
CONSOLE_SECURITY_HEADERS = [
    ('Strict-Transport-Security', POLICY),
    ('X-Frame-Options', 'SAMEORIGIN'),
    ('X-Content-Type-Options', 'nosniff'),
    ('Content-Security-Policy', "default-src 'self'"),
    ('Set-Cookie', 'private'),
]
CONSOLE_WAF_HEADERS = [('Server', 'CloudFront'), *CONSOLE_SECURITY_HEADERS]


def transport(headers=None, **overrides):
    calls = []

    def request(url, *, follow_redirects):
        calls.append((url, follow_redirects))
        response = {'url': url, 'status': 200, 'redirected': False,
                    'headers': [('Strict-Transport-Security', POLICY), ('Set-Cookie', 'private')]}
        if headers is not None:
            response['headers'] = copy.deepcopy(headers)
        response.update(overrides)
        return response

    return request, calls


def test_both_effective_routes_are_observed_without_disclosing_headers():
    request, calls = transport()
    result = observe_https(request, ORIGIN)
    assert calls == [(ORIGIN + '/console/', False), (ORIGIN + '/healthz/ready', False)]
    assert result['responses'] == [
        {'path': '/console/', 'status': 200, 'hstsMaxAge': 31536000},
        {'path': '/healthz/ready', 'status': 200, 'hstsMaxAge': 31536000}]
    encoded = json.dumps(result)
    assert 'private' not in encoded and ORIGIN not in encoded
    assert set(result) == {'startedAt', 'completedAt', 'responses'}


@pytest.mark.parametrize('origin', [
    'http://qualification.example.test', 'https://user:secret@example.test',
    'https://@example.test', 'https://example.test\n',
    'https://example.test:8443', 'https://example.test/console/',
    'https://example.test?value=secret', 'https://example.test#secret', 'https:///', 'https://example.test/?', 'https://example.test/#'])
def test_invalid_origin_fails_before_transport(origin):
    request, calls = transport()
    with pytest.raises(ValueError):
        observe_https(request, origin)
    assert not calls


@pytest.mark.parametrize('policy', [
    '', 'max-age=\u00a031536000; includeSubDomains; preload',
    'max-age=\v31536000; includeSubDomains; preload',
    'max-age=\f31536000; includeSubDomains; preload', 'max-age=31536000', 'max-age=31536000; preload',
    'max-age=31536000; includeSubDomains', 'max-age=0; includeSubDomains; preload',
    'max-age=31535999; includeSubDomains; preload',
    'max-age=31536000; max-age=0; includeSubDomains; preload',
    'max-age=-1; includeSubDomains; preload', 'max-age=1e9; includeSubDomains; preload',
    'max-age=31536000; includeSubDomains=1; preload',
    'max-age=31536000; includeSubDomains; preload=1',
    'max-age=31536000; includeSubDomains; preload, max-age=0',
    'max-age=31536000; includeSubDomains; preload\r\nSet-Cookie: private',
    'max-age=999999999999999999; includeSubDomains; preload'])
def test_inadequate_or_ambiguous_policy_fails(policy):
    request, _ = transport([('Strict-Transport-Security', policy)])
    with pytest.raises(HttpsObservationError):
        observe_https(request, ORIGIN)


@pytest.mark.parametrize('headers', [
    [], {}, [('Strict-Transport-Security', POLICY)] * 2,
    [('strict-transport-security', POLICY), ('Strict-Transport-Security', 'max-age=0')],
    [('Strict-Transport-Security', None)], [('Strict-Transport-Security',)],
    [('Strict-Transport-Security\r\n', POLICY)]])
def test_duplicate_missing_or_malformed_headers_fail(headers):
    request, _ = transport(headers)
    with pytest.raises(HttpsObservationError):
        observe_https(request, ORIGIN)


@pytest.mark.parametrize('overrides', [
    {'url': 'https://other.example.test/console/'}, {'redirected': True},
    {'redirected': None}, {'status': 302}, {'status': 503}, {'status': '200'}])
def test_redirects_and_unsuccessful_responses_fail(overrides):
    request, _ = transport(**overrides)
    with pytest.raises(HttpsObservationError):
        observe_https(request, ORIGIN)


def test_api_failure_cannot_be_hidden_by_successful_console():
    request, _ = transport()

    def missing_api_hsts(url, **options):
        response = request(url, **options)
        if url.endswith('/healthz/ready'):
            response['headers'] = []
        return response

    with pytest.raises(HttpsObservationError):
        observe_https(missing_api_hsts, ORIGIN)


def test_certificate_or_network_failure_propagates():
    def unavailable(*args, **kwargs):
        raise OSError('TLS certificate verification failed')

    with pytest.raises(OSError):
        observe_https(unavailable, ORIGIN)


def test_case_whitespace_and_quoted_decimal_policy():
    request, _ = transport([('strict-transport-security',
                            ' PRELOAD ; MAX-AGE = "63072000" ; includeSubDomains ')])
    result = observe_https(request, ORIGIN + '/')
    assert all(row['hstsMaxAge'] == 63072000 for row in result['responses'])


def _route_transport(console, api=None):
    calls = []
    sent_headers = []
    console_status, console_headers = console
    api_status, api_headers = (200, [('Strict-Transport-Security', POLICY), ('Set-Cookie', 'private')]) if api is None else api

    def request(url, *, follow_redirects, headers=None):
        calls.append((url, follow_redirects))
        sent_headers.append((url, dict(headers) if headers is not None else None))
        if url.endswith('/console/'):
            return {
                'url': url,
                'status': console_status,
                'redirected': 300 <= console_status < 400,
                'headers': copy.deepcopy(console_headers),
            }
        return {
            'url': url,
            'status': api_status,
            'redirected': 300 <= api_status < 400,
            'headers': copy.deepcopy(api_headers),
        }

    return request, calls, sent_headers


def _console_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buf.getvalue()


def _console_bundle_transport(served: dict[str, tuple[int, bytes]]):
    sent = []

    def request(url, *, follow_redirects, headers=None):
        assert follow_redirects is False
        sent.append((url, dict(headers) if headers is not None else None))
        path = url.removeprefix(ORIGIN)
        status, body = served[path]
        return {
            'url': url,
            'status': status,
            'redirected': 300 <= status < 400,
            'headers': copy.deepcopy(CONSOLE_SECURITY_HEADERS),
            'body': body,
        }

    return request, sent


def test_default_mode_still_rejects_cloudfront_403_on_console():
    request, _, _ = _route_transport((403, CONSOLE_WAF_HEADERS))
    with pytest.raises(HttpsObservationError):
        observe_https(request, ORIGIN)


def test_hardened_mode_rejects_cloudfront_403_on_console_even_with_security_headers():
    request, _, _ = _route_transport((403, CONSOLE_WAF_HEADERS))
    with pytest.raises(HttpsObservationError):
        observe_hardened_https(request, ORIGIN)


def test_hardened_mode_sends_waf_allowed_headers_and_requires_200_with_security_headers():
    request, calls, sent_headers = _route_transport((200, CONSOLE_SECURITY_HEADERS))
    result = observe_hardened_https(request, ORIGIN)
    assert calls == [(ORIGIN + '/console/', False), (ORIGIN + '/healthz/ready', False)]
    assert result['responses'] == [
        {'path': '/console/', 'status': 200, 'hstsMaxAge': 31536000},
        {'path': '/healthz/ready', 'status': 200, 'hstsMaxAge': 31536000},
    ]
    console_headers = sent_headers[0][1]
    assert console_headers == dict(https_probe.CONSOLE_CLIENT_HEADERS)
    assert console_headers['User-Agent'].startswith('Mozilla/5.0 ')
    encoded = json.dumps(result)
    for secret in ('private', 'SAMEORIGIN', 'default-src', ORIGIN):
        assert secret not in encoded


def test_hardened_mode_always_rejects_403_on_healthz_ready():
    request, _, _ = _route_transport((200, CONSOLE_SECURITY_HEADERS), api=(403, CONSOLE_WAF_HEADERS))
    with pytest.raises(HttpsObservationError):
        observe_hardened_https(request, ORIGIN)


@pytest.mark.parametrize('headers', [
    [('Strict-Transport-Security', POLICY),
     ('X-Content-Type-Options', 'nosniff'), ('Content-Security-Policy', "default-src 'self'")],
    [('Strict-Transport-Security', POLICY), ('X-Frame-Options', 'DENY'),
     ('X-Content-Type-Options', 'nosniff'), ('Content-Security-Policy', "default-src 'self'")],
    [('Strict-Transport-Security', POLICY), ('X-Frame-Options', 'SAMEORIGIN'),
     ('Content-Security-Policy', "default-src 'self'")],
    [('Strict-Transport-Security', POLICY), ('X-Frame-Options', 'SAMEORIGIN'),
     ('X-Content-Type-Options', 'sniff'), ('Content-Security-Policy', "default-src 'self'")],
    [('Strict-Transport-Security', POLICY), ('X-Frame-Options', 'SAMEORIGIN'),
     ('X-Content-Type-Options', 'nosniff')],
    [('Strict-Transport-Security', POLICY), ('X-Frame-Options', 'SAMEORIGIN'),
     ('X-Content-Type-Options', 'nosniff'), ('Content-Security-Policy', '   ')],
    [('X-Frame-Options', 'SAMEORIGIN'),
     ('X-Content-Type-Options', 'nosniff'), ('Content-Security-Policy', "default-src 'self'")],
    [*CONSOLE_SECURITY_HEADERS, ('X-Frame-Options', 'SAMEORIGIN')],
    [*CONSOLE_SECURITY_HEADERS, ('X-Content-Type-Options', 'nosniff')],
    [*CONSOLE_SECURITY_HEADERS, ('Content-Security-Policy', "default-src 'none'")],
])
def test_hardened_mode_rejects_console_200_without_complete_security_headers(headers):
    request, _, _ = _route_transport((200, headers))
    with pytest.raises(HttpsObservationError):
        observe_hardened_https(request, ORIGIN)


@pytest.mark.parametrize('status', [302, 401, 403, 404, 500, 503])
def test_hardened_mode_rejects_non_200_statuses_on_console(status):
    request, _, _ = _route_transport((status, CONSOLE_WAF_HEADERS))
    with pytest.raises(HttpsObservationError):
        observe_hardened_https(request, ORIGIN)


def test_observe_console_bundle_verifies_served_bytes_and_rejects_403_or_mismatch():
    files = {
        'index.html': b'<!doctype html><base href="/console/"><h1>Honua</h1>',
        'config.json': b'{"apiBaseUrl":"/"}\n',
        'assets/app.js': b'console.log("ok");\n',
    }
    bundle = _console_zip(files)
    expected_digest = 'sha256:' + hashlib.sha256(bundle).hexdigest()
    served = {
        '/console/': (200, files['index.html']),
        '/console/config.json': (200, files['config.json']),
        '/console/assets/app.js': (200, files['assets/app.js']),
    }
    request, sent = _console_bundle_transport(served)
    assert https_probe.observe_console_bundle(request, ORIGIN, bundle) == expected_digest
    assert all(hdrs == dict(https_probe.CONSOLE_CLIENT_HEADERS) for _, hdrs in sent)

    forbidden_request, _ = _console_bundle_transport({**served, '/console/': (403, b'blocked')})
    with pytest.raises(HttpsObservationError, match='HTTP 403'):
        https_probe.observe_console_bundle(forbidden_request, ORIGIN, bundle)

    tampered_request, _ = _console_bundle_transport({**served, '/console/assets/app.js': (200, b'corrupted')})
    with pytest.raises(HttpsObservationError, match='digest mismatch'):
        https_probe.observe_console_bundle(tampered_request, ORIGIN, bundle)


def test_observed_identities_hashes_served_console_assets_and_rejects_403_or_mismatch(tmp_path):
    files = {
        'index.html': b'<!doctype html><base href="/console/">',
        'config.json': b'{"apiBaseUrl":"/"}\n',
    }
    bundle = _console_zip(files)
    bundle_hex = hashlib.sha256(bundle).hexdigest()
    template = published_template()
    (tmp_path / 'deploy.yaml').write_bytes(template)
    (tmp_path / 'console.zip').write_bytes(bundle)
    (tmp_path / 'manifest.json').write_text(
        json.dumps({'version': 'rc', 'sha256': {'console.zip': bundle_hex}}),
        encoding='utf-8',
    )
    install = {'imageDigest': SERVER_DIGEST, 'stackUrl': ORIGIN}
    deployed = {'TemplateBody': template.decode('utf-8')}
    served = {'/console/': (200, files['index.html']), '/console/config.json': (200, files['config.json'])}

    good_request, _ = _console_bundle_transport(served)
    observed = rounds.observed_identities(
        install, deployed, rounds.InstalledFrom(tmp_path, '4' * 40, https_request=good_request),
    )
    assert observed['consoleBundleSha256'] == 'sha256:' + bundle_hex

    forbidden_request, _ = _console_bundle_transport({**served, '/console/': (403, b'waf')})
    with pytest.raises(HttpsObservationError, match='HTTP 403'):
        rounds.observed_identities(
            install, deployed, rounds.InstalledFrom(tmp_path, '4' * 40, https_request=forbidden_request),
        )

    tampered_request, _ = _console_bundle_transport({**served, '/console/': (200, b'wrong-html')})
    with pytest.raises(HttpsObservationError, match='digest mismatch'):
        rounds.observed_identities(
            install, deployed, rounds.InstalledFrom(tmp_path, '4' * 40, https_request=tampered_request),
        )

    (tmp_path / 'manifest.json').write_text(
        json.dumps({'version': 'rc', 'sha256': {'console.zip': '9' * 64}}),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='differs from package manifest'):
        rounds.observed_identities(
            install, deployed, rounds.InstalledFrom(tmp_path, '4' * 40, https_request=good_request),
        )


def test_observed_identities_fetches_console_bundle_url_when_archive_not_local(tmp_path):
    files = {
        'index.html': b'<!doctype html><base href="/console/">',
        'config.json': b'{"apiBaseUrl":"/"}\n',
    }
    bundle = _console_zip(files)
    bundle_hex = hashlib.sha256(bundle).hexdigest()
    bundle_url = 'https://packages.example.test/candidate/abc/console.zip'
    template = (
        f"Parameters:\n  ServerImageUri:\n    Type: String\n    Default: ''\n"
        f"Mappings:\n  Published:\n    Server:\n      Image: 'ghcr.io/honua-io/honua-server@{SERVER_DIGEST}'\n"
        f"    Console:\n      Url: '{bundle_url}'\n"
        f"Resources:\n  A:\n    Type: x\n"
    ).encode('utf-8')
    (tmp_path / 'deploy.yaml').write_bytes(template)
    (tmp_path / 'manifest.json').write_text(
        json.dumps({'version': 'rc', 'sha256': {'console.zip': bundle_hex}}),
        encoding='utf-8',
    )
    install = {'imageDigest': SERVER_DIGEST, 'stackUrl': ORIGIN}
    deployed = {'TemplateBody': template.decode('utf-8')}
    served = {'/console/': (200, files['index.html']), '/console/config.json': (200, files['config.json'])}
    fetched: list[str] = []

    def fetch_pkg(url: str) -> bytes:
        fetched.append(url)
        return bundle

    good_request, sent = _console_bundle_transport(served)
    observed = rounds.observed_identities(
        install, deployed,
        rounds.InstalledFrom(tmp_path, '4' * 40, https_request=good_request, fetch_package=fetch_pkg),
    )
    assert fetched == [bundle_url]
    assert observed['consoleBundleSha256'] == 'sha256:' + bundle_hex
    assert len(sent) == 2

    bad_fetch_sent: list = []

    def unexpected_request(*args, **kwargs):
        bad_fetch_sent.append((args, kwargs))
        raise AssertionError('should fail before fetching served assets')

    with pytest.raises(HttpsObservationError, match='differs from package manifest'):
        rounds.observed_identities(
            install, deployed,
            rounds.InstalledFrom(tmp_path, '4' * 40, https_request=unexpected_request, fetch_package=lambda _u: b'bad'),
        )
    assert not bad_fetch_sent
