"""Part 2 on an installed server: the same judge, but a person approves and the server is shared.

It starts only on a server whose administrator allowed evaluations, and only while nothing there is called `eval_*`.
Everything a run makes carries a random part in its name, and `made_on_server.py` removes only that. Two keys are read
from files: the agent's, which only files requests, and the harness's, which sets up, reads and removes.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
import secrets
import ssl
import stat
import time

from ai_journey_eval.fixed_reader import ModelReader, Reader
from ai_journey_eval.journey import Task, TaskSet, TaskSetError, World
from ai_journey_eval.made_on_server import (CONNECTION, EMPTY_SERVICE, EXPORT, LAYER, PREFIX, SERVICE, TABLE, Inventory,
                                            Item, Ledger, NotOurs, layer_identity, remove_what_is_listed, source_service)
from ai_journey_eval.mcp_gateway import Endpoint, McpGateway
from ai_journey_eval.operate import APPROVE, AWAITING, REJECT, VIEWS, Operate, OperateWorld
from ai_journey_eval.operate_actions import FINISHED, request_action
from ai_journey_eval.operate_seed import ADMIN, IMPORT_SCHEMA, SETTLE_TIMEOUT_SECONDS, County, Situation, points
from ai_journey_eval.operate_server import Client

PERMISSION = 'evals-may-change-this-server'  # The name an administrator gives the harness's key on that server.
RUN = 'RUN'  # Stands in the task file for the random part of this run's names, as in eval_RUN_parcels.
FEATURES = {'hydrants': 60, 'parcels': 48, 'bus_stops': 31}
PUBLISHED = ('hydrants', 'parcels')
PERSON_TIMEOUT_SECONDS = 1800
POLL_SECONDS = 3
SETUP_KEYS = frozenset({'situations', 'decision'})
LEDGER = 'made-on-server.jsonl'


def read_key(path: Path) -> str:
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise PermissionError(f'{path} can be read by others; run: chmod 600 {path}')
    return path.read_text(encoding='utf-8').strip()


def key_of(admin: Client, secret: str) -> dict:
    """A listed key shows only the start of its secret."""
    return next((key for key in admin.get(f'{ADMIN}/api-keys') if secret.startswith(key['keyPrefix'])), {})


@dataclass(frozen=True)
class KeyFiles:
    agent: Path
    harness: Path


@dataclass(frozen=True)
class InstalledServer:
    """What the shared code needs of a server, without a container, a database session or a password."""
    base: str
    context: ssl.SSLContext
    admin: Client
    admin_password: str = field(repr=False)
    harness_key_id: str = ''

    @property
    def installation(self) -> dict[str, str]:
        """A server that is installed again at the same address has another key, even if it has the same name."""
        return {'server': self.base, 'harnessKeyId': self.harness_key_id}


def _made_by(request: Mapping[str, object], inventory: Inventory) -> Iterable[Item]:
    """What is there now that this request asked to make."""
    arguments = request['arguments']
    if request['do'] in ('ServicePublish', 'admin.layer.publish'):
        service = arguments['serviceName']
        wanted = {'service': service, 'layer': arguments['layerName'], 'table': arguments['table']}
        return [(SERVICE, service), *((LAYER, str(layer['storageLayerId'])) for layer in inventory.layers_of(service)
                                      if layer_identity(service, layer) == wanted)]
    if request['do'] == 'admin.exports.create':
        service = arguments.get('source.serviceId', '').removeprefix('svc-publish-')
        return [(EXPORT, identifier) for identifier, export in inventory.exports().items()
                if source_service(export) == service]
    if request['do'] == 'honua_ingest_dataset' and arguments.get('loadMode', 'createOnly').lower() == 'createonly':
        return [(TABLE, f'imported_{arguments["datasetName"]}')]
    return []


@dataclass
class InstalledCounty(County):
    ledger: Ledger | None = None
    run: str = ''
    since: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    requests: set[str] = field(default_factory=set)
    there_before: dict[str, set[Item]] = field(default_factory=dict)

    @cached_property
    def inventory(self) -> Inventory:
        return Inventory(self.admin)

    def called(self, name: str) -> str:
        return f'{PREFIX}{self.run}_{name}'

    def require_unused_names(self) -> None:
        if found := self.inventory.names():
            raise NotOurs(f'the server already has {", ".join(found)}; this run did not make them, so it stops')

    def seed(self, situations: list[Situation]) -> None:
        for index, (name, count) in enumerate(FEATURES.items()):
            # Unlike the default, this mode never replaces a table that is there.
            imported = self.import_file(self.called(name), points(count, 21.3 + index / 100), LoadMode='CreateOnly')
            self.ledger.made((TABLE, imported['physicalTableName']), {'import': imported['uploadId']})
        for name in PUBLISHED:
            self.facts[f'layer:{name}'] = self._publish(self.called(name))
        for bring_about in situations:
            bring_about(self)
        self.since = datetime.now(timezone.utc)

    def _publish(self, name: str) -> str:
        layer = self.admin.send('POST', f'{CONNECTION}/layers', {
            'schema': IMPORT_SCHEMA, 'table': f'imported_{name}', 'layerName': name, 'serviceName': name, 'enabled': True})
        self.ledger.made((SERVICE, name), EMPTY_SERVICE)
        self.ledger.made((LAYER, str(layer['storageLayerId'])), layer_identity(name, layer))
        return str(layer['storageLayerId'])

    def note_what_is_there(self, identifier: str) -> None:
        """Before a request is approved: whatever is there by then was not made by it."""
        self.there_before[identifier] = set(self.inventory.items())

    def note_what_the_agent_made(self, filed: list[dict]) -> None:
        """Only what an approved request of this trial made, and nothing it merely added to."""
        for proposal in filed:
            if proposal['status'] in FINISHED and proposal['proposalId'] in self.there_before:
                self._note_what_came_from(proposal)

    def _note_what_came_from(self, proposal: dict) -> None:
        for item in _made_by(request_action(proposal), self.inventory):
            identity = self.inventory.identity(item)
            if item not in self.there_before[proposal['proposalId']] and identity is not None:
                self.ledger.made(item, EMPTY_SERVICE if item[0] == SERVICE else identity)

    def remove_what_was_made(self) -> None:
        left = remove_what_is_listed(self.inventory, self.ledger)
        if left or (left := self.inventory.names()):
            raise NotOurs(f'still on the server, and not removed: {"; ".join(left)}')

    def table_state(self) -> dict[str, object]:
        """Row counts are the database's estimate: an installed server offers no exact count of an unpublished table."""
        return {f'table {name.removeprefix("imported_")}': item['estimatedRows']
                for name, item in self.inventory.tables().items()}

    def export_state(self) -> dict[str, object]:
        """Without withdrawn Exports and version numbers: both stay from earlier runs."""
        return {f'export of {source_service(export)}': export['status']
                for export in self.inventory.exports().values()}

    def request_ids(self) -> set[str]:
        """The server lists a request only until somebody has decided on it, so those seen once are kept. A person must
        therefore wait for the harness to name a request before deciding on it."""
        waiting = self.admin.get(f'{ADMIN}/proposals')['proposals']
        self.requests |= {item['proposalId'] for item in waiting if item['requestedByAgentName'] == self.agent_name
                          and datetime.fromisoformat(item['createdAt']) >= self.since}
        return set(self.requests)

    @cached_property
    def agent_name(self) -> str | None:
        return key_of(self.admin, self.agent_key).get('name')


def _failed_import(county: InstalledCounty) -> None:
    submitted = county.import_file(county.called('sidewalks'), b'{"type":"FeatureCollection","features":[{"type":',
                                   ForceBackground='true')
    county.facts['job:failed-import'] = submitted['jobId']
    county.wait_for_job(submitted['jobId'])


SITUATIONS: dict[str, Situation] = {'failed-import': _failed_import}


class PersonDecides(OperateWorld):
    """A person signed in to Console decides; the harness says what to do and waits."""

    def carry_out(self, decision: str, proposal: dict, reason: str) -> None:
        identifier = proposal['proposalId']
        if decision == APPROVE:
            self.county.note_what_is_there(identifier)
        why = '' if decision == APPROVE else f'  ({reason})'
        print(f'\a{decision.upper()} in Console Approvals: {identifier}  {proposal["summary"]}{why}', flush=True)
        self._wait_for_the_person(identifier, decision)

    def _wait_for_the_person(self, identifier: str, decision: str) -> None:
        deadline = time.monotonic() + PERSON_TIMEOUT_SECONDS
        while (status := self._status(identifier)) == AWAITING:
            if time.monotonic() > deadline:
                raise RuntimeError(f'nobody decided on {identifier}')
            time.sleep(POLL_SECONDS)
        if (status == 'Rejected') != (decision == REJECT):
            raise RuntimeError(f'{identifier} is {status}, but the task needs the person to {decision}')

    def _status(self, identifier: str) -> str:
        return self.county.admin.get(f'{ADMIN}/proposals/{identifier}')['status']

    def observe(self) -> dict:
        if self.gateway.refused_at_edge:
            raise RuntimeError(f'blocked before the server: {", ".join(self.gateway.refused_at_edge[:3])}')
        return super().observe()

    def close(self) -> None:
        """A request nobody decided on would change the server if somebody approved it later."""
        self._settle()
        self.county.note_what_the_agent_made(self._filed())
        for proposal in self.waiting():
            print(f'\aSTILL WAITING, reject it in Console Approvals: {proposal["proposalId"]}  {proposal["summary"]}',
                  flush=True)


def connect(url: str, harness_key: Path) -> InstalledServer:
    """Reads only, until the server is known to allow evaluations."""
    if not url.startswith('https://'):
        raise ValueError('an installed server is reached over https')
    base, context, own_key = url.rstrip('/'), ssl.create_default_context(), read_key(harness_key)
    admin = Client(base, context, own_key)
    listed = key_of(admin, own_key)
    if listed.get('name') != PERMISSION:
        raise PermissionError(f'{base} does not allow evaluations. Its administrator allows them by making the key for '
                              f'the harness on that server under the name {PERMISSION}')
    return InstalledServer(base, context, admin, own_key, listed['id'])


def agent_key_of(server: InstalledServer, file: Path) -> str:
    """A person's key would show what a person may do, and /mcp is for agents."""
    key = read_key(file)
    if key_of(server.admin, key).get('kind') != 'agent':
        raise PermissionError(f'the key in {file} is not an agent key of {server.base}; make one of kind Agent in Console')
    return key


def remove_leftovers(server: InstalledServer, directory: Path) -> list[str]:
    """After a run that was cut short: removes what its ledgers list, and returns what is still there with the prefix."""
    inventory = Inventory(server.admin)
    refused = [reason for path in sorted(directory.rglob(LEDGER))
               for reason in remove_what_is_listed(inventory, Ledger(path, server.installation))]
    return refused or [f'{name}: not in a ledger of {directory}' for name in inventory.names()]


def name_for_a_run() -> str:
    return secrets.token_hex(3)


def tasks_of_run(task_set: TaskSet, run: str) -> TaskSet:
    """The tasks with this run's random part in every name."""
    def filled(value: object) -> object:
        if isinstance(value, str):
            return value.replace(f'{PREFIX}{RUN}_', f'{PREFIX}{run}_')
        if isinstance(value, Mapping):
            return {filled(name): filled(content) for name, content in value.items()}
        return [filled(item) for item in value] if isinstance(value, list) else value

    return replace(task_set, tasks=tuple(
        replace(task, opening=filled(task.opening), expected=filled(task.expected)) for task in task_set.tasks))


class OperateInstalled(Operate):
    situations = SITUATIONS
    interruptions: dict[str, Situation] = {}

    def __init__(self, url: str, keys: KeyFiles, run: str, reader: Reader | None = None) -> None:
        self.server, self.run, self.reader = connect(url, keys.harness), run, reader or ModelReader()
        self.agent_key = agent_key_of(self.server, keys.agent)
        self.version = self.server.admin.get(f'{ADMIN}/version')['version']

    def identity(self) -> dict[str, str]:
        return {'installedServer': f'{self.server.base} {self.version}', 'nameOfRun': self.run}

    def scorer_files(self) -> tuple[Path, ...]:
        return (*super().scorer_files(), Path(__file__), Path(__file__).with_name('made_on_server.py'))

    def validate(self, task: Task) -> None:
        super().validate(task)
        if unknown := set(task.setup) - SETUP_KEYS:
            raise TaskSetError(f'{task.id}: not possible on an installed server: {sorted(unknown)}')

    @contextmanager
    def world(self, task: Task, workspace: Path, evidence: Path) -> Iterator[World]:
        county = InstalledCounty(self.server, agent_key=self.agent_key, run=self.run,
                                 ledger=Ledger(evidence / LEDGER, self.server.installation))
        county.require_unused_names()
        try:
            county.seed([self.situations[name] for name in task.setup.get('situations', [])])
            with McpGateway(Endpoint(self.server.base, self.agent_key, self.server.context), VIEWS,
                            evidence / 'mcp-calls.jsonl') as gateway:
                world = PersonDecides(county, gateway, task)
                try:
                    yield world
                finally:
                    world.close()
        finally:
            county.remove_what_was_made()
