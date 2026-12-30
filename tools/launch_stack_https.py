"""Observe the Launch Stack's effective Console and API HSTS responses.

The producer injects a TLS-verifying transport; this module opens no connections.
Header compliance does not establish browser preload-list membership.
"""
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit


CONSOLE_PATH = '/console/'
READINESS_PATH = '/healthz/ready'
HTTP_OK = 200
HTTP_FORBIDDEN = 403
HEADER_CONTROL_RE = re.compile(r'[\x00-\x08\x0a-\x1f\x7f]')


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


def _verify_console_waf_headers(header_map):
    server = _single_header(header_map, 'server', 'Missing or ambiguous CloudFront Server header')
    require(server.lower() == 'cloudfront', 'Console 403 response is not from CloudFront')
    xfo = _single_header(header_map, 'x-frame-options', 'Missing or ambiguous Console X-Frame-Options header')
    require(xfo == 'SAMEORIGIN', 'Console 403 response lacks SAMEORIGIN X-Frame-Options policy')
    xcto = _single_header(header_map, 'x-content-type-options',
                          'Missing or ambiguous Console X-Content-Type-Options header')
    require(xcto == 'nosniff', 'Console 403 response lacks nosniff X-Content-Type-Options policy')
    csp = _single_header(header_map, 'content-security-policy',
                         'Missing or ambiguous Console Content-Security-Policy header')
    require(bool(csp) and not HEADER_CONTROL_RE.search(csp),
            'Console 403 response lacks a valid Content-Security-Policy header')


def _fetch_response(request, url):
    response = request(url, follow_redirects=False)
    require(response.get('url') == url and response.get('redirected') is False,
            'Response was redirected or belongs to another URL')
    status = response.get('status')
    require(type(status) is int, 'Console or API readiness response was unsuccessful')
    header_map = _collect_headers(response.get('headers'))
    age = _hsts_age_from_map(header_map)
    return status, header_map, age


def _observe_ok_route(request, origin, path):
    status, _, age = _fetch_response(request, origin + path)
    require(status == HTTP_OK, 'Console or API readiness response was unsuccessful')
    return {'path': path, 'status': status, 'hstsMaxAge': age}


def _observe_console_ok_route(request, origin):
    return _observe_ok_route(request, origin, CONSOLE_PATH)


def _observe_console_waf_route(request, origin):
    status, header_map, age = _fetch_response(request, origin + CONSOLE_PATH)
    if status == HTTP_FORBIDDEN:
        _verify_console_waf_headers(header_map)
    else:
        require(status == HTTP_OK, 'Console or API readiness response was unsuccessful')
    return {'path': CONSOLE_PATH, 'status': status, 'hstsMaxAge': age}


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
    """Request Console/API on a hardened stack where WAF BotControl may block /console/.

    Accepts HTTP 200 or CloudFront HTTP 403 carrying the Console security headers policy
    on /console/, while /healthz/ready always requires HTTP 200 and hardened HSTS.
    """
    return _observe_routes(request, origin, _observe_console_waf_route)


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
