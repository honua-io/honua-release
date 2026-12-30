"""Registrations with Systems Manager that a hard-kill install made: each lets its holder act as the agent role."""
from __future__ import annotations

from dataclasses import dataclass
import json

from gate_leftovers.account import Account
from gate_leftovers.rules import Kept
from gate_stacks import GATE_PREFIX
from live_failure_suite.fault_agent import AGENT_ROLE_NAME

NODE, ACTIVATION = 'managed-node', 'ssm-activation'
REMOVE_REASON = 'an operator has to remove it: no live gate install has this registration'
MANAGED_NODES = {'Key': 'ResourceType', 'Values': ['ManagedInstance']}
STACK_TAG = 'honua:stack-name'


@dataclass(frozen=True)
class Registrations:
    known: frozenset[str]
    left: tuple[Kept, ...]


def read_registrations(account: Account) -> Registrations:
    """All that carry the gate tag or act as the agent role, and those of them without a live gate install."""
    live = sorted({stack['StackName'] for stack in account.live_stacks if stack['StackName'].startswith(GATE_PREFIX)})
    nodes = {name: node for name, node in _nodes(account).items() if _acts_as_the_agent(node)}
    nodes |= _nodes(account, {'Key': 'tag:HonuaGate', 'Values': ['true']})
    of_live = _nodes(account, {'Key': f'tag:{STACK_TAG}', 'Values': live}) if live else {}
    left = [Kept(NODE, name, REMOVE_REASON, f"registered {node.get('RegistrationDate')}, {node.get('PingStatus')}")
            for name, node in nodes.items() if name not in of_live]
    activations = {item['ActivationId']: item for item in account.rows('ActivationList', 'ssm', 'describe-activations')
                   if _acts_as_the_agent(item) or _tags(item).get('HonuaGate') == 'true'}
    left += [Kept(ACTIVATION, name, REMOVE_REASON, f"expires {item.get('ExpirationDate')}")
             for name, item in activations.items() if _tags(item).get(STACK_TAG) not in live]
    return Registrations(frozenset({*nodes, *activations}), tuple(left))


def _nodes(account: Account, *filters: dict) -> dict[str, dict]:
    """AWS does not show the tags of a node, so each tag is asked for by a filter."""
    return {node['InstanceId']: node for node in account.rows(
        'InstanceInformationList', 'ssm', 'describe-instance-information',
        '--filters', json.dumps([MANAGED_NODES, *filters]))}


def _acts_as_the_agent(item: dict) -> bool:
    return item.get('IamRole', '').rsplit('/', 1)[-1] == AGENT_ROLE_NAME


def _tags(item: dict) -> dict[str, str]:
    return {tag['Key']: tag['Value'] for tag in item.get('Tags') or []}
