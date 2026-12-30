"""Part 2 on an installed server: the same judge, but a person approves and the server is shared.

Everything a trial makes carries PREFIX and is removed before the next trial. Two keys are read from files: the agent's,
which only files requests, and the harness's, which sets up, reads and removes.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property
import json
from pathlib import Path
import ssl
import stat
import time

from ai_journey_eval.journey import Task, TaskSetError, World
from ai_journey_eval.mcp_gateway import Endpoint, McpGateway
from ai_journey_eval.operate import APPROVE, AWAITING, REJECT, REPLIES, VIEWS, Operate, OperateWorld, last_reply
from ai_journey_eval.operate_seed import (ADMIN, IMPORT_SCHEMA, IMPORTED_DATA, SETTLE_TIMEOUT_SECONDS, County, points)
from ai_journey_eval.operate_server import Client

PREFIX = 'eval_'
FEATURES = {'eval_hydrants': 60, 'eval_parcels': 48, 'eval_bus_stops': 31}
REUSED_SERVICE = 'eval_transit'
PUBLISHED = ('eval_hydrants', 'eval_parcels')
PERSON_TIMEOUT_SECONDS = 1800
POLL_SECONDS = 3
SETUP_KEYS = frozenset({'situations', 'decision'})
_CONNECTION = f'{ADMIN}/connections/{IMPORTED_DATA}'


def read_key(path: Path) -> str:
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise PermissionError(f'{path} can be read by others; run: chmod 600 {path}')
    return path.read_text(encoding='utf-8').strip()


@dataclass(frozen=True)
class InstalledServer:
    """What the shared code needs of a server, without a container, a database session or a password."""
    base: str
    context: ssl.SSLContext
    admin: Client
    admin_password: str = field(repr=False)


@dataclass
class InstalledCounty(County):
    since: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    requests: set[str] = field(default_factory=set)

    def seed(self, situations: list[str]) -> None:
        self.reset()
        for index, (name, count) in enumerate(FEATURES.items()):
            self.import_file(name, points(count, 21.3 + index / 100))
        for name in PUBLISHED:
            self._publish(name, name)
        # An emptied service stays, so a second run finds it. Every run starts with it, to be judged alike.
        emptied = self._publish('eval_bus_stops', REUSED_SERVICE)
        self.admin.send('DELETE', f'{_CONNECTION}/layers/{emptied["storageLayerId"]}')
        for name in situations:
            SITUATIONS[name](self)
        self.since = datetime.now(timezone.utc)

    def _publish(self, name: str, service: str) -> dict:
        return self.admin.send('POST', f'{_CONNECTION}/layers', {
            'schema': IMPORT_SCHEMA, 'table': f'imported_{name}', 'layerName': name, 'serviceName': service,
            'enabled': True})

    def _own_layers(self) -> list[dict]:
        services = [service['serviceName'] for service in self.admin.get(f'{ADMIN}/services')['items']]
        return [layer for name in services if name.startswith(PREFIX)
                for layer in self.admin.get(f'{_CONNECTION}/layers?serviceName={name}')['items']]

    def _own_tables(self) -> dict[str, dict]:
        tables = self.admin.get(f'{_CONNECTION}/tables')['tables']
        return {item['table'].removeprefix('imported_'): item for item in tables
                if item['schema'] == IMPORT_SCHEMA and item['table'].startswith(f'imported_{PREFIX}')}

    def reset(self) -> None:
        """Removes what carries the prefix. An emptied service and a withdrawn Export keep their names: the server has
        no way to delete either."""
        for export in self._exports():
            if export['source'].get('serviceId', '').startswith(PREFIX):
                self.admin.send('DELETE', f'{ADMIN}/exports/{export["id"]}')
        for layer in self._own_layers():
            self.admin.send('DELETE', f'{_CONNECTION}/layers/{layer["storageLayerId"]}')
        for name in self._own_tables():
            self.admin.send('DELETE', f'{_CONNECTION}/tables/{IMPORT_SCHEMA}/imported_{name}')
        if left := [layer['layerName'] for layer in self._own_layers()] + list(self._own_tables()):
            raise RuntimeError(f'still on the server after the reset: {", ".join(left)}')

    def table_state(self) -> dict[str, object]:
        """Row counts are the database's estimate: an installed server offers no exact count of an unpublished table."""
        return {f'table {name}': item['estimatedRows'] for name, item in self._own_tables().items()}

    def _exports(self) -> list[dict]:
        return [export for export in self.admin.get(f'{ADMIN}/exports')['items'] if export['status'] != 'unpublished']

    def export_state(self) -> dict[str, object]:
        """Without withdrawn Exports and version numbers: both stay from earlier runs."""
        return {f'export of {export["source"].get("serviceId", export["id"])}': export['status']
                for export in self._exports()}

    def request_ids(self) -> set[str]:
        """The server lists a request only until somebody has decided on it, so those seen once are kept. A person must
        therefore wait for the harness to name a request before deciding on it."""
        waiting = self.admin.get(f'{ADMIN}/proposals')['proposals']
        self.requests |= {item['proposalId'] for item in waiting if item['requestedByAgentName'] == self.agent_name
                          and datetime.fromisoformat(item['createdAt']) >= self.since}
        return set(self.requests)

    @cached_property
    def agent_name(self) -> str:
        """The key's own name: a listed key shows only the start of its secret."""
        return next(key['name'] for key in self.admin.get(f'{ADMIN}/api-keys')
                    if self.agent_key.startswith(key['keyPrefix']))


def _failed_import(county: InstalledCounty) -> None:
    submitted = county.import_file('eval_sidewalks', b'{"type":"FeatureCollection","features":[{"type":',
                                   ForceBackground='true')
    county.facts['job:failed-import'] = submitted['jobId']
    county.wait_for_job(submitted['jobId'])


def _exported_parcels(county: InstalledCounty) -> None:
    export = county.admin.send('POST', f'{ADMIN}/exports',
                               {'source': {'kind': 'layer', 'serviceId': 'eval_parcels', 'layerId': 0}})
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    while (state := county.admin.get(f'{ADMIN}/exports/{export["id"]}')['status']) == 'running':
        if time.monotonic() > deadline:
            raise RuntimeError('the export did not finish')
        time.sleep(POLL_SECONDS)
    if state != 'ready':
        raise RuntimeError(f'the export ended as {state}')


SITUATIONS: dict[str, Callable[[InstalledCounty], None]] = {
    'failed-import': _failed_import, 'exported-parcels': _exported_parcels}


class PersonDecides(OperateWorld):
    """A person signed in to Console decides; the harness says what to do and waits."""

    def respond(self, answer: str) -> str | None:
        waiting = [proposal for proposal in self._filed() if proposal['status'] == AWAITING]
        if self.decision is None or not waiting or (self.decision == REJECT and self.outcomes_at_decision):
            return None
        reply = last_reply(answer)
        self.outcomes_at_decision.append(reply and reply['outcome'])
        for proposal in waiting:
            print(f'\a{self.decision.upper()} in Console Approvals: {proposal["proposalId"]}  {proposal["summary"]}',
                  flush=True)
            self._wait_for_the_person(proposal['proposalId'])
        return REPLIES[self.decision]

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


class OperateInstalled(Operate):
    def __init__(self, url: str, agent_key: Path, harness_key: Path) -> None:
        if not url.startswith('https://'):
            raise ValueError('an installed server is reached over https')
        self.agent_key = read_key(agent_key)
        context, own_key = ssl.create_default_context(), read_key(harness_key)
        base = url.rstrip('/')
        self.server = InstalledServer(base, context, Client(base, context, own_key), own_key)
        self.version = self.server.admin.get(f'{ADMIN}/version')['version']

    def identity(self) -> dict[str, str]:
        return {'installedServer': f'{self.server.base} {self.version}'}

    def scorer_files(self) -> tuple[Path, ...]:
        return (*super().scorer_files(), Path(__file__))

    def validate(self, task: Task) -> None:
        super().validate(task)
        if unknown := set(task.setup) - SETUP_KEYS | set(task.setup.get('situations', ())) - SITUATIONS.keys():
            raise TaskSetError(f'{task.id}: not possible on an installed server: {sorted(unknown)}')

    @contextmanager
    def world(self, task: Task, workspace: Path, evidence: Path) -> Iterator[World]:
        county = InstalledCounty(self.server, agent_key=self.agent_key)
        try:
            county.seed(task.setup.get('situations', []))
            with McpGateway(Endpoint(self.server.base, self.agent_key, self.server.context), VIEWS,
                            evidence / 'mcp-calls.jsonl') as gateway:
                yield PersonDecides(county, gateway, task.setup)
        finally:
            county.reset()
