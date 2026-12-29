"""Bounded GitHub CLI requests without authentication or response logging."""
import json
import re
import subprocess
import sys
import time

TRANSIENT = ('error connecting', 'could not resolve host', 'connection reset by peer',
             'tls', 'timeout', 'timed out', 'temporary failure in name resolution')


def _classify_failure(stderr: str) -> tuple[int | None, str, bool, bool]:
    error = stderr.lower()
    status = re.search(r'HTTP (\d{3})', stderr, re.IGNORECASE)
    code = int(status.group(1)) if status else None
    label = f'HTTP {code}' if code is not None else 'non-transient response'
    rate_limited = code == 429 or (code == 403 and 'rate limit' in error)
    transient_http = code is not None and 500 <= code < 600
    transient = rate_limited or transient_http or any(s in error for s in TRANSIENT)
    return code, label, rate_limited, transient


def gh(*args, payload=None):
    """Retry the SAME request; never auth, log request bodies, or print raw responses."""
    cmd = ['gh', *args]
    if payload is not None:
        cmd += ['--input', '-']
    target = args[1] if len(args) > 1 else args[0]
    waited = 0
    delays = iter([10, 30, 60, 120, 80])
    last_label = 'transient response'
    while True:
        p = subprocess.run(cmd, input=None if payload is None else json.dumps(payload),
                           text=True, capture_output=True)
        if p.returncode == 0:
            return json.loads(p.stdout) if p.stdout.strip() else None
        code, label, rate_limited, transient = _classify_failure(p.stderr)
        if not transient:
            raise ValueError(f'GitHub request failed ({label}): {target}')
        last_label = label if code is not None else 'transient response'
        if waited >= 300:
            break
        # Rate-limit waits share the network retry budget; never device-auth or re-auth.
        delay = min(60 if rate_limited else next(delays, 80), 300 - waited)
        if rate_limited:
            print(f'GitHub {label}: sleeping {delay} seconds before retrying the same request.', file=sys.stderr)
        else:
            print(f'Transient GitHub failure; retry budget used {waited}/300 seconds.', file=sys.stderr)
        time.sleep(delay)
        waited += delay
    raise ValueError(f'GitHub request failed ({last_label}) after the full 300-second network retry budget: {target}')

