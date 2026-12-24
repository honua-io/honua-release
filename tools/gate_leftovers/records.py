"""The list a person approves: which leftovers may be deleted, and the digest that fixes the list."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path

LIST_SCHEMA = 'honua.gate-leftovers.v1'


class ListRefused(ValueError):
    """The approved list is not the one that was approved, or not for this account."""


@dataclass(frozen=True, order=True)
class Candidate:
    resource_type: str
    identifier: str
    container: str
    created: str
    size_bytes: int | None
    owner_stack_ids: tuple[str, ...]
    reason: str
    waits_for: tuple[str, ...] = ()

    def same_resource(self, other: Candidate) -> bool:
        """Whether it is still what was listed: made at the same time by the same stacks, and nothing was added."""
        if None not in (self.size_bytes, other.size_bytes) and self.size_bytes > other.size_bytes:
            return False
        return (self.resource_type, self.identifier, self.container, self.created, self.owner_stack_ids) == (
            other.resource_type, other.identifier, other.container, other.created, other.owner_stack_ids)


@dataclass(frozen=True)
class Scope:
    account: str
    region: str


def list_bytes(scope: Scope, generated_at: str, candidates: list[Candidate]) -> bytes:
    document = {'schema': LIST_SCHEMA, **asdict(scope), 'generated_at': generated_at,
                'items': [asdict(item) for item in sorted(
                    candidates, key=lambda item: (item.resource_type, item.container, item.identifier))]}
    return (json.dumps(document, indent=2) + '\n').encode()


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _candidate(item: dict) -> Candidate:
    return Candidate(**{**item, 'owner_stack_ids': tuple(item['owner_stack_ids']),
                        'waits_for': tuple(item['waits_for'])})


def read_approved(path: Path, approved_sha256: str, scope: Scope) -> list[Candidate]:
    content = path.read_bytes()
    if digest(content) != approved_sha256:
        raise ListRefused('the list file does not match the approved SHA-256')
    try:
        document = json.loads(content)
        listed = Scope(document['account'], document['region'])
        candidates = [_candidate(item) for item in document['items']]
    except (KeyError, TypeError, ValueError):
        raise ListRefused('the approved file is not a leftover list') from None
    if document.get('schema') != LIST_SCHEMA:
        raise ListRefused('the approved file is not a leftover list')
    if listed != scope:
        raise ListRefused('the approved list is for another account or region')
    return candidates
