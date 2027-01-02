"""The one way a tool creates an API key and addresses /mcp, where the server accepts only an agent's credential.

A credential is an agent's when the server says so: in its reply to `issue_key`, in its key list
(`admit_listed_key`), or in the grants it reported for a key another client created (`admit_granted_key`,
which trusts the caller to pass that report). A token this repository signed for an agent counts too.
`mcp_path` and `mcp_url` refuse every other credential, so a person's key or the admin password never
reaches /mcp.
"""
from __future__ import annotations

import base64
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import hashlib
import json
import os
import sys
import time

API_KEYS = '/api/v1/admin/api-keys'
AGENT_GRANT = 'agent'
FULL_AGENT_GRANTS = (AGENT_GRANT, 'admin:read', 'admin:write', 'read:*')
READING_AGENT_GRANTS = (AGENT_GRANT, 'read:*')
BEARER = 'Bearer '
# Digests of the agent credentials this process admitted. The environment carries them to the drivers it starts.
ADMITTED = 'HONUA_ADMITTED_AGENT_DIGESTS'


class NotAnAgentCredential(ValueError):
    pass


@dataclass(frozen=True)
class KeyRequest:
    name: str
    permissions: tuple[str, ...]
    lifetime_seconds: int = 3600

    @property
    def kind(self) -> str:
        return 'agent' if AGENT_GRANT in self.permissions else 'standard'

    @property
    def body(self) -> dict:
        expires = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + self.lifetime_seconds))
        return {'name': self.name, 'kind': self.kind, 'permissions': list(self.permissions), 'expiresAt': expires}


@dataclass(frozen=True)
class IssuedKey:
    id: str
    secret: str


def issue_key(create: Callable[[dict], dict], request: KeyRequest) -> IssuedKey:
    """Create a key with `create`, which posts the body to the key route and returns the reply's data."""
    created = create(request.body)
    record = created.get('apiKey') if isinstance(created, dict) else None
    identifier = record.get('id') if isinstance(record, dict) else None
    secret = created.get('key') if isinstance(created, dict) else None
    if not all(isinstance(value, str) and value for value in (identifier, secret)):
        raise ValueError(f'the server created no key for {request.name}')
    if request.kind == 'agent':
        if record.get('kind') != 'agent':
            raise NotAnAgentCredential(f'the server did not create {request.name} as an agent key')
        _admit(secret)
    return IssuedKey(identifier, secret)


def admit_listed_key(listing: dict, secret: str) -> dict | None:
    """The one active agent key in an admin API key listing that starts the secret, or None."""
    matches = [record for record in listing.get('data') or [] if record.get('status') == 'active' and record.get('kind') == 'agent'
               and record.get('keyPrefix') and secret.startswith(record['keyPrefix'])]
    if len(matches) != 1:
        return None
    _admit(secret)
    return matches[0]


def admit_granted_key(permissions: Iterable[str], secret: str) -> None:
    """Admit a key another client created. Pass the permissions the server reported, not the ones requested."""
    if AGENT_GRANT not in permissions:
        raise NotAnAgentCredential('a key without the agent grant is not an agent key')
    _admit(secret)


def is_admitted(credential: str) -> bool:
    return _digest(credential) in os.environ.get(ADMITTED, '').split(',') or _is_agent_token(credential)


def mcp_path(credential: str) -> str:
    """The /mcp path for a request that presents this agent credential."""
    if not credential or not is_admitted(credential):
        raise NotAnAgentCredential('/mcp accepts only an agent credential, and this one is not known to be one')
    return '/mcp'


def mcp_url(base_url: str, credential: str) -> str:
    return base_url.rstrip('/') + mcp_path(credential)


def _admit(secret: str) -> None:
    known = {digest for digest in os.environ.get(ADMITTED, '').split(',') if digest}
    os.environ[ADMITTED] = ','.join(sorted(known | {_digest(secret)}))


def _digest(credential: str) -> str:
    return hashlib.sha256(credential.encode()).hexdigest()


def _is_agent_token(credential: str) -> bool:
    parts = credential.removeprefix(BEARER).split('.')
    if len(parts) != 3:
        return False
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + '=' * (-len(parts[1]) % 4)))
    except ValueError:
        return False
    return isinstance(claims, dict) and claims.get('client_type') == 'agent'


if __name__ == '__main__':
    print(json.dumps(KeyRequest(sys.argv[1], FULL_AGENT_GRANTS).body))
