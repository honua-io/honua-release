"""Part 2 on an installed server: the same judge, but a person approves and the server is shared.

The harness removes only what this run made: every Layer, table and Export is written to a ledger when it comes into
being, and nothing is removed for its name. It starts only on a server whose administrator allowed evaluations, and only
while nothing there is called `eval_*`. Two keys are read from files: the agent's, which only files requests, and the
harness's, which sets up, reads and removes.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property
import json
from pathlib import Path
import ssl
import stat
import time

from ai_journey_eval.fixed_reader import ModelReader, Reader
from ai_journey_eval.journey import Task, TaskSetError, World
from ai_journey_eval.mcp_gateway import Endpoint, McpGateway
from ai_journey_eval.operate import AWAITING, REJECT, REPLIES, VIEWS, Operate, OperateWorld
from ai_journey_eval.operate_actions import FINISHED, request_action
from ai_journey_eval.operate_seed import (ADMIN, IMPORT_SCHEMA, IMPORTED_DATA, SETTLE_TIMEOUT_SECONDS, County,
                                          Situation, points)
from ai_journey_eval.operate_server import Client

PERMISSION = 'evals-may-change-this-server'  # The name an administrator gives the harness's key on that server.
PREFIX = 'eval_'
FEATURES = {'eval_hydrants': 60, 'eval_parcels': 48, 'eval_bus_stops': 31}
REUSED_SERVICE = 'eval_transit'
PUBLISHED = ('eval_hydrants', 'eval_parcels')
PERSON_TIMEOUT_SECONDS = 1800
POLL_SECONDS = 3
SETUP_KEYS = frozenset({'situations', 'decision'})
LEDGER = 'made-on-server.jsonl'
EXPORT, LAYER, TABLE = 'export', 'layer', 'table'  # In the order they can be removed.
WITHDRAWN = 'unpublished'
_CONNECTION = f'{ADMIN}/connections/{IMPORTED_DATA}'


class NotOurs(RuntimeError):
    """Something on the server is not known to be this run's, so the harness leaves it alone and stops."""


def read_key(path: Path) -> str:
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise PermissionError(f'{path} can be read by others; run: chmod 600 {path}')
    return path.read_text(encoding='utf-8').strip()


def key_named(admin: Client, secret: str) -> str | None:
    """A listed key shows only the start of its secret."""
    return next((key['name'] for key in admin.get(f'{ADMIN}/api-keys') if secret.startswith(key['keyPrefix'])), None)


@dataclass(frozen=True)
class InstalledServer:
    """What the shared code needs of a server, without a container, a database session or a password."""
    base: str
    context: ssl.SSLContext
    admin: Client
    admin_password: str = field(repr=False)


class Ledger:
    """What a run made on one server, by the id the server gave it. Written at once, so that it outlives a crash."""

    def __init__(self, path: Path, server: str) -> None:
        self.path, self.server = path, server
        self.entries: list[tuple[str, str]] = []
        for line in path.read_text(encoding='utf-8').splitlines() if path.is_file() else ():
            entry = json.loads(line)
            if entry['server'] != server:
                raise NotOurs(f'{path} belongs to {entry["server"]}')
            self._apply(entry)

    def _apply(self, entry: dict) -> None:
        item = entry['kind'], entry['id']
        if entry['made']:
            self.entries.append(item)
        else:
            self.entries.remove(item)

    def _write(self, kind: str, identifier: str, made: bool) -> None:
        entry = {'server': self.server, 'kind': kind, 'id': identifier, 'made': made}
        with self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(entry) + '\n')
        self._apply(entry)

    def made(self, kind: str, identifier: object) -> None:
        if (kind, str(identifier)) not in self.entries:
            self._write(kind, str(identifier), True)

    def removed(self, kind: str, identifier: str) -> None:
        self._write(kind, identifier, False)

    def of(self, kind: str) -> list[str]:
        return [identifier for known, identifier in self.entries if known == kind]


class Inventory:
    """The Layers, tables and Exports on the server, by id."""

    def __init__(self, admin: Client) -> None:
        self.admin = admin

    def layers(self) -> dict[str, dict]:
        """Only of services that carry the prefix: a run makes no other."""
        services = [service['serviceName'] for service in self.admin.get(f'{ADMIN}/services')['items']]
        return {str(layer['storageLayerId']): layer | {'serviceName': name} for name in services if name.startswith(PREFIX)
                for layer in self.admin.get(f'{_CONNECTION}/layers?serviceName={name}')['items']}

    def tables(self) -> dict[str, dict]:
        return {item['table']: item for item in self.admin.get(f'{_CONNECTION}/tables')['tables']
                if item['schema'] == IMPORT_SCHEMA and item['table'].startswith(f'imported_{PREFIX}')}

    def exports(self) -> dict[str, dict]:
        return {export['id']: export for export in self.admin.get(f'{ADMIN}/exports')['items']
                if export['status'] != WITHDRAWN and str(export['source'].get('serviceId', '')).startswith(PREFIX)}

    def names(self) -> list[str]:
        return [*(f'export {identifier}' for identifier in self.exports()),
                *(f'layer {layer["serviceName"]}/{layer["layerName"]}' for layer in self.layers().values()),
                *(f'table {name}' for name in self.tables())]

    def remove(self, ledger: Ledger) -> None:
        paths = {EXPORT: (self.exports, f'{ADMIN}/exports'), LAYER: (self.layers, f'{_CONNECTION}/layers'),
                 TABLE: (self.tables, f'{_CONNECTION}/tables/{IMPORT_SCHEMA}')}
        for kind, (existing, path) in paths.items():
            present = existing()
            for identifier in ledger.of(kind):
                if identifier in present:  # The agent may have been asked to delete it.
                    self.admin.send('DELETE', f'{path}/{identifier}')
                ledger.removed(kind, identifier)


@dataclass
class InstalledCounty(County):
    ledger: Ledger | None = None
    since: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    requests: set[str] = field(default_factory=set)

    @cached_property
    def inventory(self) -> Inventory:
        return Inventory(self.admin)

    def require_unused_names(self) -> None:
        if found := self.inventory.names():
            raise NotOurs(f'the server already has {", ".join(found)}; this run did not make them, so it stops')

    def seed(self, situations: list[Situation]) -> None:
        for index, (name, count) in enumerate(FEATURES.items()):
            # Unlike the default, this mode never replaces a table that is there.
            self.import_file(name, points(count, 21.3 + index / 100), LoadMode='CreateOnly')
            self.ledger.made(TABLE, f'imported_{name}')
        for name in PUBLISHED:
            self.facts[f'layer:{name.replace("_", "-")}'] = self._publish(name, name)
        # An emptied service stays, so a second run finds it. Every run starts with it, to be judged alike.
        emptied = self._publish('eval_bus_stops', REUSED_SERVICE)
        self.admin.send('DELETE', f'{_CONNECTION}/layers/{emptied}')
        self.ledger.removed(LAYER, emptied)
        for bring_about in situations:
            bring_about(self)
        self.since = datetime.now(timezone.utc)

    def _publish(self, name: str, service: str) -> str:
        identifier = str(self.admin.send('POST', f'{_CONNECTION}/layers', {
            'schema': IMPORT_SCHEMA, 'table': f'imported_{name}', 'layerName': name, 'serviceName': service,
            'enabled': True})['storageLayerId'])
        self.ledger.made(LAYER, identifier)
        return identifier

    def note_what_the_agent_made(self, filed: list[dict]) -> None:
        """By the requests of this trial that ran. The server had nothing with the prefix before, so what such a request
        names and the ledger lacks came from it."""
        for request in map(request_action, filed):
            if request['status'] not in FINISHED:
                continue
            arguments = request['arguments']
            if request['do'] == 'ServicePublish':
                for identifier, layer in self.inventory.layers().items():
                    if (layer['serviceName'], layer['table']) == (arguments.get('serviceName'), arguments.get('table')):
                        self.ledger.made(LAYER, identifier)
            elif request['do'] == 'admin.exports.create':
                source = arguments.get('source.serviceId', '').removeprefix('svc-publish-')
                for identifier, export in self.inventory.exports().items():
                    if export['source']['serviceId'].removeprefix('svc-publish-') == source:
                        self.ledger.made(EXPORT, identifier)
            elif request['do'] == 'honua_ingest_dataset':
                table = f'imported_{arguments["datasetName"]}'
                if table in self.inventory.tables():
                    self.ledger.made(TABLE, table)

    def remove_what_was_made(self) -> None:
        self.inventory.remove(self.ledger)
        if left := self.inventory.names():
            raise NotOurs(f'still on the server, and not made by this run: {", ".join(left)}')

    def table_state(self) -> dict[str, object]:
        """Row counts are the database's estimate: an installed server offers no exact count of an unpublished table."""
        return {f'table {name.removeprefix("imported_")}': item['estimatedRows']
                for name, item in self.inventory.tables().items()}

    def export_state(self) -> dict[str, object]:
        """Without withdrawn Exports and version numbers: both stay from earlier runs."""
        return {f'export of {export["source"]["serviceId"]}': export['status']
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
        return key_named(self.admin, self.agent_key)


def _failed_import(county: InstalledCounty) -> None:
    submitted = county.import_file('eval_sidewalks', b'{"type":"FeatureCollection","features":[{"type":',
                                   ForceBackground='true')
    county.facts['job:failed-import'] = submitted['jobId']
    county.wait_for_job(submitted['jobId'])


SITUATIONS: dict[str, Situation] = {'failed-import': _failed_import}


class PersonDecides(OperateWorld):
    """A person signed in to Console decides; the harness says what to do and waits."""

    def respond(self, answer: str) -> str | None:
        waiting = self.waiting()
        if self.decision is None or not waiting or (self.decision == REJECT and self.answers_at_decision):
            return None
        self.answers_at_decision.append(answer)
        for proposal in waiting:
            print(f'\a{self.decision.upper()} in Console Approvals: {proposal["proposalId"]}  {proposal["summary"]}',
                  flush=True)
            self._wait_for_the_person(proposal['proposalId'])
        return REPLIES[self.decision]

    def waiting(self) -> list[dict]:
        return [proposal for proposal in self._filed() if proposal['status'] == AWAITING]

    def _wait_for_the_person(self, identifier: str) -> None:
        deadline = time.monotonic() + PERSON_TIMEOUT_SECONDS
        while (status := self._status(identifier)) == AWAITING:
            if time.monotonic() > deadline:
                raise RuntimeError(f'nobody decided on {identifier}')
            time.sleep(POLL_SECONDS)
        if (status == 'Rejected') != (self.decision == REJECT):
            raise RuntimeError(f'{identifier} is {status}, but the task needs the person to {self.decision}')

    def _status(self, identifier: str) -> str:
        return self.county.admin.get(f'{ADMIN}/proposals/{identifier}')['status']

    def observe(self) -> dict:
        if self.gateway.refused_at_edge:
            raise RuntimeError(f'blocked before the server: {", ".join(self.gateway.refused_at_edge[:3])}')
        return super().observe()

    def close(self) -> None:
        """A request nobody decided on would change the server if somebody approved it later."""
        self.county.note_what_the_agent_made(self._filed())
        for proposal in self.waiting():
            print(f'\aSTILL WAITING, reject it in Console Approvals: {proposal["proposalId"]}  {proposal["summary"]}',
                  flush=True)


def connect(url: str, harness_key: Path) -> InstalledServer:
    """Reads only, until the server is known to allow evaluations."""
    if not url.startswith('https://'):
        raise ValueError('an installed server is reached over https')
    base, context, own_key = url.rstrip('/'), ssl.create_default_context(), read_key(harness_key)
    server = InstalledServer(base, context, Client(base, context, own_key), own_key)
    if key_named(server.admin, own_key) != PERMISSION:
        raise PermissionError(f'{base} does not allow evaluations. Its administrator allows them by making the key for '
                              f'the harness on that server under the name {PERMISSION}')
    return server


def remove_leftovers(server: InstalledServer, directory: Path) -> None:
    """After a run that was cut short: removes what its ledgers list, and nothing else."""
    for path in sorted(directory.rglob(LEDGER)):
        Inventory(server.admin).remove(Ledger(path, server.base))


class OperateInstalled(Operate):
    situations = SITUATIONS
    interruptions: dict[str, Situation] = {}

    def __init__(self, url: str, agent_key: Path, harness_key: Path, reader: Reader | None = None) -> None:
        self.server, self.reader = connect(url, harness_key), reader or ModelReader()
        self.agent_key = read_key(agent_key)
        self.version = self.server.admin.get(f'{ADMIN}/version')['version']

    def identity(self) -> dict[str, str]:
        return {'installedServer': f'{self.server.base} {self.version}'}

    def scorer_files(self) -> tuple[Path, ...]:
        return (*super().scorer_files(), Path(__file__))

    def validate(self, task: Task) -> None:
        super().validate(task)
        if unknown := set(task.setup) - SETUP_KEYS:
            raise TaskSetError(f'{task.id}: not possible on an installed server: {sorted(unknown)}')

    @contextmanager
    def world(self, task: Task, workspace: Path, evidence: Path) -> Iterator[World]:
        county = InstalledCounty(self.server, agent_key=self.agent_key,
                                 ledger=Ledger(evidence / LEDGER, self.server.base))
        county.require_unused_names()
        try:
            county.seed([self.situations[name] for name in task.setup.get('situations', [])])
            with McpGateway(Endpoint(self.server.base, self.agent_key, self.server.context), VIEWS,
                            evidence / 'mcp-calls.jsonl') as gateway:
                world = PersonDecides(county, gateway, task.setup.get('decision'))
                try:
                    yield world
                finally:
                    world.close()
        finally:
            county.remove_what_was_made()
