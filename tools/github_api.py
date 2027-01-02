"""Bounded GitHub CLI requests without authentication or response logging."""
import json
import re
import subprocess
import sys
import time

from typing import NamedTuple

TRANSIENT = ('error connecting', 'could not resolve host', 'connection reset by peer',
             'tls', 'timeout', 'timed out', 'temporary failure in name resolution')
THROTTLING_MARKERS = (
    'rate limit',
    'secondary rate',
    'too many requests',
    'temporarily blocked',
    'automated requests',
    'abuse detection',
)


class _Failure(NamedTuple):
    code: int | None
    label: str
    rate_limited: bool
    transient: bool


def is_throttling_message(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in THROTTLING_MARKERS)


def _classify_failure(stderr: str) -> _Failure:
    error = stderr.lower()
    status = re.search(r'HTTP (\d{3})', stderr, re.IGNORECASE)
    code = int(status.group(1)) if status else None
    rate_limited = code == 429 or (code == 403 and is_throttling_message(error))
    transient_http = code is not None and 500 <= code < 600
    transient = rate_limited or transient_http or (code is None and any(s in error for s in TRANSIENT))
    if code is not None:
        label = f'HTTP {code}'
    else:
        label = 'transient response' if transient else 'non-transient response'
    return _Failure(code=code, label=label, rate_limited=rate_limited, transient=transient)


def gh(*args, payload=None):
    """Retry the SAME request; never auth, log request bodies, or print raw responses."""
    cmd = ['gh', *args]
    if payload is not None:
        cmd += ['--input', '-']
    target = args[1] if len(args) > 1 else args[0]
    waited = 0
    delays = iter([10, 30, 60, 120, 80])
    while True:
        p = subprocess.run(cmd, input=None if payload is None else json.dumps(payload),
                           text=True, capture_output=True)
        if p.returncode == 0:
            return json.loads(p.stdout) if p.stdout.strip() else None
        failure = _classify_failure(p.stderr)
        if not failure.transient:
            raise ValueError(f'GitHub request failed ({failure.label}): {target}')
        if waited >= 300:
            raise ValueError(
                f'GitHub request failed ({failure.label}) after the full 300-second network retry budget: {target}')
        # Rate-limit waits share the network retry budget; never device-auth or re-auth.
        delay = min(60 if failure.rate_limited else next(delays, 80), 300 - waited)
        if failure.rate_limited:
            print(f'GitHub {failure.label}: sleeping {delay} seconds before retrying the same request.', file=sys.stderr)
        else:
            print(f'Transient GitHub failure; retry budget used {waited}/300 seconds.', file=sys.stderr)
        time.sleep(delay)
        waited += delay

