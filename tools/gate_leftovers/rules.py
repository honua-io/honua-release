"""The safety rules. A leftover may be deleted only when every one of them holds; what cannot be read is kept."""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
import datetime as dt
import re

from gate_leftovers.account import READ_ERRORS, Account, Recorded, describe_error
from gate_leftovers.kinds import (
    KEPT, KINDS, RECOVERY_POINT, SERVICE_LOG_GROUP, SNAPSHOT, Details, Leftover, describe, is_listed,
    size_of,
)
from gate_leftovers.records import Candidate
from gate_leftovers.usage import Usage, User
from gate_stacks import DELETED, GATE_PREFIX
from launch_stack_observations import ObservationError

MINIMUM_AGE = dt.timedelta(days=7)
STACK_ID_RE = re.compile(r'^arn:aws:cloudformation:[a-z0-9-]+:[0-9]{12}:stack/[^/]+/[0-9a-f-]+$')
# The gate's own fixtures, whatever a stack's history says about them.
NEVER_RE = re.compile(r'^honua-gate-templates|honua-audit|tfstate|terraform-state|^honua-gate/idp/|honua-gate-reaper'
                      r'|^HonuaGate|:secret:honua-gate/idp/')
TEMPLATE_BUCKET = 'TemplateBucket'
# CloudFormation deleted the database or cluster these come from; only they stay.
KINDS_OF_DELETED_SOURCES = frozenset({SNAPSHOT, SERVICE_LOG_GROUP})
UNREADABLE_REASON = 'could not be read'
NO_OWNER_REASON = 'no deleted stack on record made it'


@dataclass(frozen=True)
class Kept:
    resource_type: str
    identifier: str
    reason: str
    detail: str = ''


@dataclass(frozen=True)
class Protected:
    """Private configuration: stacks by exact id, and further names or ARNs that must stay."""

    entries: tuple[str, ...]

    @classmethod
    def parse(cls, text: str) -> Protected:
        entries = tuple(text.split())
        if not any(STACK_ID_RE.fullmatch(entry) for entry in entries):
            raise ObservationError('the protected list must hold at least one full stack id')
        return cls(entries)

    @property
    def stack_ids(self) -> list[str]:
        return [entry for entry in self.entries if STACK_ID_RE.fullmatch(entry)]

    def covers(self, name: str) -> bool:
        return any(name.casefold() in entry.casefold() or entry.casefold() in name.casefold()
                   for entry in self.entries)


class Judge:
    def __init__(self, account: Account, protected: Protected) -> None:
        self._account = account
        self._protected = protected
        self._usage = Usage(account)

    def judge(self, leftover: Leftover, may_go_first: Collection[User] = ()) -> Candidate | Kept | None:
        """A candidate, the reason to keep it, or None when it does not exist.

        Users named in may_go_first do not keep it: they are on the same list, and it waits for them.
        """
        try:
            return self._judge(leftover, may_go_first)
        except READ_ERRORS as error:
            return Kept(leftover.kind, leftover.identifier, UNREADABLE_REASON, describe_error(error))

    def _judge(self, leftover: Leftover, may_go_first: Collection[User]) -> Candidate | Kept | None:
        reason = self._origin_refusal(leftover, [leftover.identifier]) if is_listed(self._account, leftover) else ''
        if reason:
            return Kept(leftover.kind, leftover.identifier, reason)
        details = describe(self._account, leftover)
        if details is None:
            return None
        reason = self._refusal(leftover, details)
        if reason:
            return Kept(leftover.kind, leftover.identifier, reason)
        users = self._usage.users_of(leftover)
        for reason, found in ((UNREADABLE_REASON, self._usage.unknown_users(leftover)), ('still in use', users)):
            blocking = found - set(may_go_first)
            if blocking:
                return Kept(leftover.kind, leftover.identifier, reason, ', '.join(
                    f'{kind} {name}' for kind, name in sorted(blocking)))
        return self._candidate(leftover, details, users)

    def _origin_refusal(self, leftover: Leftover, names: Collection[str]) -> str:
        if any(NEVER_RE.search(name) for name in names) or any(map(self._protected.covers, names)):
            return 'protected'
        if not leftover.owners:
            return NO_OWNER_REASON
        for owner in leftover.owners:
            reason = self._owner_refusal(owner, leftover.kind)
            if reason:
                return reason
        return ''

    def _refusal(self, leftover: Leftover, details: Details) -> str:
        names = [leftover.identifier, *details.names]
        reason = self._origin_refusal(leftover, names)
        if reason:
            return reason
        if KINDS[leftover.kind].carries_gate_tag and details.tags.get('HonuaGate') != 'true':
            return 'not tagged HonuaGate=true'
        if any(name.casefold() in self._account.live_text for name in names):
            return 'a live stack refers to it'
        return 'already scheduled for deletion' if details.scheduled else details.problem

    def _owner_refusal(self, owner: Recorded, kind: str) -> str:
        summary = owner.stack
        reason = self._stack_identity_refusal(summary)
        if reason:
            return reason
        expected = DELETED if kind in KINDS_OF_DELETED_SOURCES else KEPT
        if owner.logical_id == TEMPLATE_BUCKET or owner.status != expected:
            return 'the record of its stack does not show a leftover'
        lineage = self._owner_lineage(summary)
        if lineage is None:
            return 'the parent of its stack is not deleted'
        for stack in lineage:
            reason = self._stack_summary_refusal(stack)
            if reason:
                return reason
        for stack in lineage:
            reason = self._described_owner_refusal(stack['StackId'])
            if reason:
                return reason
        return ''

    def _owner_lineage(self, summary: dict) -> list[dict] | None:
        lineage = [summary]
        seen = {summary['StackId']}
        pending = [summary[key] for key in ('ParentId', 'RootId') if key in summary]
        while pending:
            ancestor_id = pending.pop(0)
            if ancestor_id in seen:
                continue
            seen.add(ancestor_id)
            ancestor = self._account.deleted_stacks.get(ancestor_id)
            if ancestor is None:
                return None
            lineage.append(ancestor)
            pending.extend(ancestor[key] for key in ('ParentId', 'RootId') if key in ancestor)
        return lineage

    def _stack_identity_refusal(self, summary: dict) -> str:
        name = summary['StackName']
        if not name.startswith(GATE_PREFIX):
            return 'a stack without the gate prefix made it'
        if name in self._protected.entries or summary['StackId'] in self._protected.entries:
            return 'its stack is protected'
        return ''

    def _stack_summary_refusal(self, summary: dict) -> str:
        reason = self._stack_identity_refusal(summary)
        if reason:
            return reason
        if any(stack['StackName'] == summary['StackName'] for stack in self._account.live_stacks):
            return 'a live stack has the name of its stack'
        if self._account.now - dt.datetime.fromisoformat(summary['DeletionTime']) < MINIMUM_AGE:
            return 'its stack was deleted less than 7 days ago'
        return ''

    def _described_owner_refusal(self, stack_id: str) -> str:
        stack = self._account.deleted_stack(stack_id)
        if stack['StackStatus'] != DELETED:
            return 'its stack is not deleted'
        if any(tag['Key'] == 'keep' for tag in stack.get('Tags') or []):
            return 'its stack is tagged keep'
        return ''

    def _candidate(self, leftover: Leftover, details: Details, users: set[User]) -> Candidate:
        stacks = {owner.stack['StackId']: owner.stack for owner in leftover.owners}
        gate_tag = ('tagged HonuaGate=true' if KINDS[leftover.kind].carries_gate_tag
                    else 'named after a database or cluster of the stack')
        if leftover.kind == RECOVERY_POINT:
            gate_tag = 'its vault is tagged HonuaGate=true'
        origin = '; '.join(f"left by {stack['StackName']}, deleted {stack['DeletionTime']}"
                           for stack in stacks.values())
        return Candidate(
            resource_type=leftover.kind, identifier=leftover.identifier, container=leftover.container,
            created=dt.datetime.fromisoformat(details.created).astimezone(dt.timezone.utc).isoformat(),
            size_bytes=size_of(self._account, leftover, details), owner_stack_ids=tuple(sorted(stacks)),
            reason=f'{origin}; {gate_tag}; no live stack has that name or refers to it',
            waits_for=tuple(sorted(f'{kind} {name}' for kind, name in users)))
