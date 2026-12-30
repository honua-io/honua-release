"""List mode: every leftover that may be deleted, and why each other one stays. It changes nothing."""
from __future__ import annotations

from dataclasses import dataclass, field

from gate_leftovers.account import READ_ERRORS, Account, describe_error, in_parallel
from gate_leftovers.kinds import (
    BUCKET, KEPT, KINDS, LOG_GROUP, PARAMETER, RECORDED_TYPES, ROLE, SECRET, VAULT, Leftover,
)
from gate_leftovers.records import Candidate
from gate_leftovers.registrations import REMOVE_REASON, read_registrations
from gate_leftovers.rules import NO_OWNER_REASON, UNREADABLE_REASON, Judge, Kept, Protected
from gate_leftovers.usage import User
from gate_stacks import GATE_PREFIX
from launch_stack_observations import ObservationError


@dataclass
class Listing:
    candidates: list[Candidate] = field(default_factory=list)
    kept: list[Kept] = field(default_factory=list)
    judged: set[str] = field(default_factory=set)

    def add(self, other: Listing) -> None:
        self.candidates += other.candidates
        self.kept += other.kept
        self.judged |= other.judged

    @property
    def unreadable(self) -> int:
        return sum(item.reason == UNREADABLE_REASON for item in self.kept)

    @property
    def to_remove(self) -> int:
        return sum(item.reason == REMOVE_REASON for item in self.kept)


def protected_stack_states(account: Account, protected: Protected) -> list[dict]:
    """How the protected stacks look now, to compare before and after a deletion run."""
    by_id = {stack['StackId']: stack for stack in account.stacks}
    if not set(protected.stack_ids) <= set(by_id):
        raise ObservationError('a protected stack is not in this account')
    return [{'stack_id': stack_id, 'status': by_id[stack_id]['StackStatus'],
             'last_updated': by_id[stack_id].get('LastUpdatedTime', ''),
             'resources': len(account.resources(stack_id))} for stack_id in protected.stack_ids]


def _resource_name(arn: str) -> str:
    """The name in an ARN, without the account and the type that may precede it."""
    resource = arn.split(':', 5)[-1]
    return resource.split('/' if '/' in resource else ':', 1)[-1]


def _unproven(account: Account, judged: set[str]) -> list[Kept]:
    """What looks like the gate's but was not judged, because CloudFormation forgets a deleted stack after 90 days."""
    named = {VAULT: account.vaults, BUCKET: account.buckets, LOG_GROUP: account.log_groups,
             PARAMETER: account.parameters, SECRET: account.secrets, ROLE: account.roles}
    unproven = [Kept(kind, name, NO_OWNER_REASON) for kind, names in named.items() for name in names
                if GATE_PREFIX in name and name not in judged and name.casefold() not in account.live_text]
    known = tuple(judged | {item.identifier for item in unproven})
    return unproven + [Kept('tagged resource', arn, NO_OWNER_REASON) for arn in account.gate_tagged
                       if not arn.endswith(known) and _resource_name(arn).casefold() not in account.live_text]


def _unhandled(account: Account) -> list[Kept]:
    return [Kept('other resource', physical_id, 'this tool does not handle its type; it may still exist', resource_type)
            for (resource_type, physical_id), owners in account.recorded.items()
            if resource_type not in RECORDED_TYPES.values() and any(
                owner.status == KEPT and owner.stack['StackName'].startswith(GATE_PREFIX) for owner in owners)]


def _unread(kind: str, error: BaseException) -> Kept:
    return Kept(kind, '(all)', UNREADABLE_REASON, describe_error(error))


def _judge_kind(judge: Judge, leftovers: list[Leftover], may_go_first: set[User]) -> Listing:
    listing = Listing()
    for leftover, verdict in zip(leftovers, in_parallel(lambda item: judge.judge(item, may_go_first), leftovers)):
        listing.judged.add(leftover.identifier)
        if isinstance(verdict, Candidate):
            listing.candidates.append(verdict)
        elif verdict is not None:
            listing.kept.append(verdict)
    return listing


def list_leftovers(account: Account, protected: Protected) -> Listing:
    listing = Listing()
    judge = Judge(account, protected)
    # Without these nothing can be judged, so a failure here ends the run.
    _ = account.recorded, account.live_text
    for name, kind in KINDS.items():
        may_go_first = {(item.resource_type, item.identifier) for item in listing.candidates}
        try:
            listing.add(_judge_kind(judge, kind.find(account), may_go_first))
        except READ_ERRORS as error:
            listing.kept.append(_unread(name, error))
    listing.kept += _unhandled(account)
    try:
        registrations = read_registrations(account)
        listing.kept += registrations.left
        listing.judged |= registrations.known
    except READ_ERRORS as error:
        listing.kept.append(_unread('registrations with Systems Manager', error))
    try:
        listing.kept += _unproven(account, listing.judged)
    except READ_ERRORS as error:
        listing.kept.append(_unread('resources without a recorded stack', error))
    return listing
