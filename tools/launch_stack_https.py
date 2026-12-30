"""Observe the Launch Stack's HTTPS security headers and served Console bundle assets.

The producer injects a TLS-verifying transport; this module opens no connections.
Header compliance does not establish browser preload-list membership.
"""
import hashlib
import http.client
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from agent_console_bundle_archive import MAX_BUNDLE_UNCOMPRESSED, read_console_bundle_members


CONSOLE_PATH = '/console/'
READINESS_PATH = '/healthz/ready'
HTTP_OK = 200
ASSET_FETCH_ATTEMPTS = 3
HEADER_CONTROL_RE = re.compile(r'[\x00-\x08\x0a-\x1f\x7f]')
CONSOLE_ENTRY_FILES = ('index.html', 'config.json')
CONSOLE_USER_AGENT = 'Mozilla/5.0 (X11; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0'
CONSOLE_CLIENT_HEADERS = (
    ('User-Agent', CONSOLE_USER_AGENT),
    ('Accept', 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'),
    ('Accept-Language', 'en-US,en;q=0.9'),
    ('Accept-Encoding', 'identity'),
)
CONSOLE_ASSET_HEADERS = (
    ('User-Agent', CONSOLE_USER_AGENT),
    ('Accept', '*/*'),
    ('Accept-Language', 'en-US,en;q=0.9'),
    ('Accept-Encoding', 'identity'),
)


class HttpsObservationError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise HttpsObservationError(reason)


def checked_origin(origin):
    require(isinstance(origin, str) and not re.search(r'[\x00-\x20\x7f]', origin),
            'Invalid HTTPS origin characters')
    require('?' not in origin and '#' not in origin, 'Origin must not contain delimiters')
    parsed = urlsplit(origin)
    require(parsed.scheme == 'https' and parsed.hostname and parsed.username is None
            and parsed.password is None and parsed.port in (None, 443)
            and parsed.path in ('', '/') and not parsed.query and not parsed.fragment,
            'Expected one HTTPS frontend origin')
    return origin.rstrip('/')


def _collect_headers(headers):
    require(isinstance(headers, list), 'Transport must preserve repeated headers')
    collected = {}
    for entry in headers:
        require(isinstance(entry, (tuple, list)) and len(entry) == 2
                and all(isinstance(part, str) for part in entry), 'Malformed response headers')
        name, value = entry
        require(not any(c in name + value for c in '\r\n'), 'Invalid response header characters')
        collected.setdefault(name.lower(), []).append(value)
    return collected


def _single_header(header_map, name, reason):
    values = header_map.get(name, [])
    require(len(values) == 1, reason)
    return values[0].strip()


def _hsts_age_from_map(header_map):
    raw_policy = _single_header(header_map, 'strict-transport-security', 'Missing or ambiguous HSTS policy')
    directives = {}
    for directive in raw_policy.split(';'):
        match = re.fullmatch(r'[ \t]*([A-Za-z][A-Za-z-]*)(?:[ \t]*=[ \t]*("[0-9]+"|[0-9]+))?[ \t]*', directive)
        require(match is not None, 'Malformed HSTS directive')
        name, value = match.groups()
        name = name.lower()
        require(name not in directives and name in ('max-age', 'includesubdomains', 'preload'),
                'Duplicate or unsupported HSTS directive')
        directives[name] = value
    require(set(directives) == {'max-age', 'includesubdomains', 'preload'},
            'Incomplete hardened HSTS policy')
    require(directives['includesubdomains'] is None and directives['preload'] is None
            and directives['max-age'] is not None, 'Invalid HSTS directive value')
    digits = directives['max-age'].strip('"')
    require(len(digits) <= 12, 'HSTS lifetime is out of range')
    age = int(digits)
    require(age >= 31536000, 'HSTS lifetime is shorter than one year')
    return age


def hsts_age(headers):
    return _hsts_age_from_map(_collect_headers(headers))


def call_console_request(request, url):
    return request(url, follow_redirects=False, headers=dict(CONSOLE_CLIENT_HEADERS))


def _verify_console_security_headers(header_map):
    xfo = _single_header(header_map, 'x-frame-options', 'Missing or ambiguous Console X-Frame-Options header')
    require(xfo == 'SAMEORIGIN', 'Console response lacks SAMEORIGIN X-Frame-Options policy')
    xcto = _single_header(header_map, 'x-content-type-options',
                          'Missing or ambiguous Console X-Content-Type-Options header')
    require(xcto == 'nosniff', 'Console response lacks nosniff X-Content-Type-Options policy')
    csp = _single_header(header_map, 'content-security-policy',
                         'Missing or ambiguous Console Content-Security-Policy header')
    require(bool(csp) and not HEADER_CONTROL_RE.search(csp),
            'Console response lacks a valid Content-Security-Policy header')


def _parse_response(response, url):
    require(response.get('url') == url and response.get('redirected') is False,
            'Response was redirected or belongs to another URL')
    status = response.get('status')
    require(type(status) is int, 'Console or API readiness response was unsuccessful')
    header_map = _collect_headers(response.get('headers'))
    age = _hsts_age_from_map(header_map)
    return status, header_map, age


def _fetch_response(request, url):
    return _parse_response(request(url, follow_redirects=False), url)


def _observe_ok_route(request, origin, path):
    status, _, age = _fetch_response(request, origin + path)
    require(status == HTTP_OK, 'Console or API readiness response was unsuccessful')
    return {'path': path, 'status': status, 'hstsMaxAge': age}


def _observe_console_ok_route(request, origin):
    return _observe_ok_route(request, origin, CONSOLE_PATH)


def _observe_console_hardened_route(request, origin):
    url = origin + CONSOLE_PATH
    status, header_map, age = _parse_response(call_console_request(request, url), url)
    require(status == HTTP_OK, f'Console response must be HTTP 200, got HTTP {status}')
    _verify_console_security_headers(header_map)
    return {'path': CONSOLE_PATH, 'status': status, 'hstsMaxAge': age}


def _safe_bundle_members(bundle_bytes):
    try:
        members = read_console_bundle_members(bundle_bytes)
    except ValueError as error:
        raise HttpsObservationError(str(error)) from None
    require(set(CONSOLE_ENTRY_FILES) <= set(members),
            'Console bundle must contain index.html and config.json')
    return members


def console_bundle_url(package_template):
    from cfn_template import parse_template_body
    document = parse_template_body(package_template.decode('utf-8'))
    mappings = document.get('Mappings') if isinstance(document, dict) else None
    published = mappings.get('Published') if isinstance(mappings, dict) else None
    console = published.get('Console') if isinstance(published, dict) else None
    url = console.get('Url') if isinstance(console, dict) else None
    parsed = urlsplit(url) if isinstance(url, str) and not re.search(r'[\x00-\x20\x7f]', url) else None
    require(parsed is not None and parsed.scheme == 'https' and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment,
            'Installer package has no console.zip archive or Mappings.Published.Console.Url')
    return url


def default_https_transport():
    from run_launch_stack_qualification import _StrictHttpsTransport
    return _StrictHttpsTransport()


def load_console_bundle(package_dir, package_template, fetch_package):
    archive = package_dir / 'console.zip'
    if archive.is_file():
        require(archive.stat().st_size <= MAX_BUNDLE_UNCOMPRESSED,
                'Local Console bundle exceeds maximum archive size')
        return archive.read_bytes()
    data = fetch_package(console_bundle_url(package_template))
    require(isinstance(data, bytes) and len(data) <= MAX_BUNDLE_UNCOMPRESSED,
            'Fetched Console bundle exceeds maximum archive size')
    return data


def _is_served_by_name(member):
    """CloudFront rewrites extensionless /console/* paths to /console/index.html."""
    return '.' in member.rsplit('/', 1)[-1]


def _console_asset_url(origin, member):
    if member == 'index.html':
        return origin + CONSOLE_PATH
    return origin + CONSOLE_PATH + quote(member, safe='/')


def _try_fetch_asset(request, url, request_spec):
    headers, max_bytes = request_spec
    try:
        return request(url, follow_redirects=False, headers=headers, max_bytes=max_bytes), None
    except (OSError, http.client.HTTPException) as error:
        return None, error


def _fetch_served_asset(request, url, request_spec):
    last_error = None
    for _ in range(ASSET_FETCH_ATTEMPTS):
        response, last_error = _try_fetch_asset(request, url, request_spec)
        if last_error is None:
            return response
    raise last_error


def _verify_served_asset(request, origin, entry):
    member, expected_bytes = entry
    url = _console_asset_url(origin, member)
    headers = dict(CONSOLE_CLIENT_HEADERS if member == 'index.html' else CONSOLE_ASSET_HEADERS)
    response = _fetch_served_asset(request, url, (headers, len(expected_bytes)))
    require(response.get('url') == url and response.get('redirected') is False,
            'Console asset response was redirected or belongs to another URL')
    status = response.get('status')
    require(type(status) is int and status == HTTP_OK,
            f'Console asset response must be HTTP 200, got HTTP {status}')
    body = response.get('body')
    require(isinstance(body, bytes), 'Console asset response must include raw bytes body')
    require(len(body) == len(expected_bytes)
            and hashlib.sha256(body).hexdigest() == hashlib.sha256(expected_bytes).hexdigest(),
            f'Served Console asset digest mismatch for {url}')


def _bundle_digest(bundle_bytes):
    require(isinstance(bundle_bytes, bytes) and bool(bundle_bytes), 'Console bundle bytes are required')
    return 'sha256:' + hashlib.sha256(bundle_bytes).hexdigest()


def _verify_served_bundle(request, origin, bundle_bytes):
    origin = checked_origin(origin)
    members = _safe_bundle_members(bundle_bytes)
    for name in sorted(members):
        if not _is_served_by_name(name):
            continue
        _verify_served_asset(request, origin, (name, members[name]))


def observe_console_bundle(request, origin, bundle_bytes):
    """Fetch every served Console asset with WAF-allowed headers, hash its bytes, and return bundle sha256."""
    digest = _bundle_digest(bundle_bytes)
    _verify_served_bundle(request, origin, bundle_bytes)
    return digest


def verify_console_bundle(request, origin, bundle_and_expected):
    """Verify `bundle_bytes` matches `expected` and every served Console asset matches its bytes."""
    bundle_bytes, expected = bundle_and_expected
    digest = _bundle_digest(bundle_bytes)
    require(digest == expected, f'Served Console bundle digest {digest} differs from package manifest {expected}')
    _verify_served_bundle(request, origin, bundle_bytes)
    return digest


def _observe_routes(request, origin, observe_console):
    origin = checked_origin(origin)
    started = datetime.now(timezone.utc).isoformat()
    console_obs = observe_console(request, origin)
    api_obs = _observe_ok_route(request, origin, READINESS_PATH)
    return {
        'startedAt': started,
        'completedAt': datetime.now(timezone.utc).isoformat(),
        'responses': [console_obs, api_obs],
    }


def observe_https(request, origin):
    """Request Console/API without redirects using the producer's bound TLS client.

    request(url, follow_redirects=False) must verify certificates and hostname,
    preserve duplicate header pairs and return url/status/headers/redirected.
    Do not supply a transport that disables TLS validation or follows redirects.
    Transport errors propagate; bodies, cookies and header values are not emitted.
    """
    return _observe_routes(request, origin, _observe_console_ok_route)


def observe_hardened_https(request, origin):
    """Request Console/API on a hardened stack using WAF-allowed browser headers on /console/.

    request(url, follow_redirects=False, headers=...) must verify certificates and hostname,
    forward request headers, preserve duplicate response header pairs and return
    url/status/headers/redirected. Requires HTTP 200 and Console security headers
    (HSTS, X-Frame-Options, X-Content-Type-Options, and Content-Security-Policy) on /console/,
    and HTTP 200 with hardened HSTS on /healthz/ready.
    """
    return _observe_routes(request, origin, _observe_console_hardened_route)


def observe_readiness_https(request, origin):
    """Request /healthz/ready with hardened HSTS when no Console bundle is deployed into S3."""
    origin = checked_origin(origin)
    started = datetime.now(timezone.utc).isoformat()
    api_obs = _observe_ok_route(request, origin, READINESS_PATH)
    return {
        'startedAt': started,
        'completedAt': datetime.now(timezone.utc).isoformat(),
        'responses': [api_obs],
    }
