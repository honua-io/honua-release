"""How old evidence may be. Each producer declares it in the release promise or the gate plan.

`expiresAfterDays` is for what can change while the candidate stays the same: a live stack, a published package, a model,
the list of known vulnerabilities. `boundTo` is for a test of the exact image or commit. Its result stays true, so it has
no upper age."""
from __future__ import annotations

import datetime as dt

EXPIRES, BOUND = 'expiresAfterDays', 'boundTo'
AGE_FIELDS = frozenset({EXPIRES, BOUND})
SERVER_DIGEST, SOURCE_COMMIT = 'serverDigest', 'sourceCommit'
MAY_BE_BOUND = {'full-ci': SOURCE_COMMIT, 'commit-evidence': SOURCE_COMMIT, 'cite': SERVER_DIGEST, 'aot-regression': SERVER_DIGEST,
                'aot-soak': SERVER_DIGEST, 'security-regression': SERVER_DIGEST, 'agent-default-deny': SERVER_DIGEST,
                'other-conformance-suites': SERVER_DIGEST}


def declaration_problems(kind: str, name: str, producer: dict) -> list[str]:
    """Why the producer does not say, in exactly one way, how long its evidence counts, or why it must expire. `kind` is `row` or `producer`."""
    where = f'{kind} {name}'
    if len(AGE_FIELDS & set(producer)) != 1:
        return [f'{where}: exactly one of {EXPIRES} and {BOUND} is required']
    if EXPIRES in producer and (type(producer[EXPIRES]) is not int or producer[EXPIRES] <= 0):
        return [f'{where}: {EXPIRES} must be a positive number of days']
    if BOUND in producer and name not in MAY_BE_BOUND:
        return [f'{where}: its evidence can go stale, so it must declare {EXPIRES}']
    if BOUND in producer and producer[BOUND] != MAY_BE_BOUND[name]:
        return [f'{where}: {BOUND} must be {MAY_BE_BOUND[name]}']
    return []


def oldest_allowed(producer: dict, now: dt.datetime, narrowed: dt.timedelta | None = None) -> dt.datetime | None:
    """The earliest moment that still counts, or None for a bound result. An operator can narrow the age, never widen it."""
    if BOUND in producer:
        return None
    declared = dt.timedelta(days=producer[EXPIRES])
    return now - (declared if narrowed is None else min(declared, narrowed))


def longest_days(contract: dict) -> int:
    return max(row['producer'][EXPIRES] for row in contract['rows'] if EXPIRES in row['producer'])
