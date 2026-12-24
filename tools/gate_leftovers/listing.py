"""List mode: every leftover that may be deleted, and why each other one stays. It changes nothing."""
from __future__ import annotations

from dataclasses import dataclass, field

from gate_leftovers.account import READ_ERRORS, Account, describe_error, in_parallel
from gate_leftovers.kinds import BUCKET, KINDS, LOG_GROUP, SECRET, VAULT, Leftover
from gate_leftovers.records import Candidate
from gate_leftovers.rules import UNREADABLE_REASON, Judge, Kept, Protected
from gate_stacks import GATE_PREFIX
from launch_stack_observations import ObservationError


@dataclass
class Listing:
    candidates: list[Candidate] = field(default_factory=list)
    kept: list[Kept] = field(default_factory=list)

    @property
    def unreadable(self) -> int:
        return sum(item.reason == UNREADABLE_REASON for item in self.kept)


def protected_stack_states(account: Account, protected: Protected) -> list[dict]:
    """How the protected stacks look now, to compare before and after a deletion run."""
    by_id = {stack['StackId']: stack for stack in account.stacks}
    if not set(protected.stack_ids) <= set(by_id):
        raise ObservationError('a protected stack is not in this account')
    return [{'stack_id': stack_id, 'status': by_id[stack_id]['StackStatus'],
             'last_updated': by_id[stack_id].get('LastUpdatedTime', ''),
             'resources': len(account.resources(stack_id))} for stack_id in protected.stack_ids]


def _unowned(account: Account) -> list[Leftover]:
    """Gate-named resources that no stack on record made: CloudFormation forgets a deleted stack after 90 days."""
    names = {VAULT: account.vaults, BUCKET: account.buckets, LOG_GROUP: account.log_groups, SECRET: account.secrets}
    recorded = {physical_id for _, physical_id in account.recorded}
    found = {leftover.identifier for kind in KINDS.values() for leftover in kind.find(account)}
    return [Leftover(kind, name, ()) for kind, listed in names.items() for name in listed
            if GATE_PREFIX in name and name not in recorded | found and name.casefold() not in account.live_text]


def _judge_kind(account: Account, judge: Judge, name: str, listing: Listing) -> None:
    try:
        leftovers = KINDS[name].find(account)
    except READ_ERRORS as error:
        listing.kept.append(Kept(name, '(all)', UNREADABLE_REASON, describe_error(error)))
        return
    earlier = {(item.resource_type, item.identifier) for item in listing.candidates}
    for verdict in in_parallel(lambda leftover: judge.judge(leftover, earlier), leftovers):
        if isinstance(verdict, Candidate):
            listing.candidates.append(verdict)
        elif verdict is not None:
            listing.kept.append(verdict)


def list_leftovers(account: Account, protected: Protected) -> Listing:
    listing = Listing()
    judge = Judge(account, protected)
    # Read once before the parallel part. Without them nothing can be judged, so a failure here ends the run.
    _ = account.recorded, account.live_text
    for name in KINDS:
        _judge_kind(account, judge, name, listing)
    if not listing.unreadable:
        listing.kept += [Kept(item.kind, item.identifier, 'no deleted stack on record made it')
                         for item in _unowned(account)]
    return listing
