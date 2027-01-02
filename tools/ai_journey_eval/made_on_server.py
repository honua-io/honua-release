"""What a run made on a shared server, and its removal.

Every object is noted in a ledger as soon as it exists, with what the server says about it. It is removed only while the
server is the same installation and still says the same about it. Whatever differs stays and is reported.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from http import HTTPStatus
import json
from pathlib import Path

from ai_journey_eval.operate_seed import ADMIN, IMPORT_SCHEMA, IMPORTED_DATA
from ai_journey_eval.operate_server import ApiRefusal, Client

PREFIX = 'eval_'
EXPORT, LAYER, SERVICE, TABLE = 'export', 'layer', 'service', 'table'
WITHDRAWN = 'unpublished'
CONNECTION = f'{ADMIN}/connections/{IMPORTED_DATA}'
DELETED_AT = {EXPORT: f'{ADMIN}/exports', LAYER: f'{CONNECTION}/layers', SERVICE: f'{CONNECTION}/services',
              TABLE: f'{CONNECTION}/tables/{IMPORT_SCHEMA}'}  # In the order they can be removed.
EMPTY_SERVICE = {'layers': []}

type Item = tuple[str, str]  # Its kind and its id.
type Identity = Mapping[str, object]  # What tells an object from a later one with the same id.


class NotOurs(RuntimeError):
    """Something on the server is not this run's to change."""


class Ledger:
    """Written at once, so that it outlives a crash. `installation` tells this server from a later one at its address."""

    def __init__(self, path: Path, installation: Mapping[str, str]) -> None:
        self.path, self.installation = path, dict(installation)
        self.entries: dict[Item, Identity] = {}
        for entry in self._recorded():
            if entry['installation'] != self.installation:
                raise NotOurs(f'{path} belongs to another installation: {entry["installation"]}')
            self._apply(entry)

    def _recorded(self) -> list[dict]:
        text = self.path.read_text(encoding='utf-8') if self.path.is_file() else ''
        complete, _, cut_short = text.rpartition('\n')
        if cut_short:
            print(f'{self.path}: the last line was cut short and is left out: {cut_short}', flush=True)
            self.path.write_text(complete + '\n' if complete else '', encoding='utf-8')
        return [json.loads(line) for line in complete.splitlines()]

    def _apply(self, entry: dict) -> None:
        item = entry['kind'], entry['id']
        if 'made' in entry:
            self.entries[item] = entry['made']
        else:
            del self.entries[item]

    def _write(self, item: Item, event: dict) -> None:
        entry = {'installation': self.installation, 'kind': item[0], 'id': item[1], **event}
        with self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(entry) + '\n')
        self._apply(entry)

    def made(self, item: Item, identity: Identity) -> None:
        self._write(item, {'made': identity})

    def removed(self, item: Item) -> None:
        self._write(item, {'removed': True})


class Inventory:
    """The Exports, Layers, services and tables on the server."""

    def __init__(self, admin: Client) -> None:
        self.admin = admin

    def layers_of(self, service: str) -> list[dict]:
        return self.admin.every_item(f'{CONNECTION}/layers?serviceName={service}')

    def services(self) -> list[str]:
        return [name for service in self.admin.every_item(f'{ADMIN}/services')
                if (name := service['serviceName']).startswith(PREFIX)]

    def tables(self) -> dict[str, dict]:
        return {item['table']: item for item in self.admin.get(f'{CONNECTION}/tables')['tables']
                if item['schema'] == IMPORT_SCHEMA and item['table'].startswith(f'imported_{PREFIX}')}

    def exports(self) -> dict[str, dict]:
        return {export['id']: export for export in self.admin.every_item_by_offset(f'{ADMIN}/exports')
                if export['status'] != WITHDRAWN and source_service(export).startswith(PREFIX)}

    def items(self) -> dict[Item, str]:
        """Everything with the prefix, and the name a person knows it by."""
        services = self.services()
        return {**{(EXPORT, identifier): identifier for identifier in self.exports()},
                **{(LAYER, str(layer['storageLayerId'])): f'{service}/{layer["layerName"]}'
                   for service in services for layer in self.layers_of(service)},
                **{(SERVICE, name): name for name in services}, **{(TABLE, name): name for name in self.tables()}}

    def names(self) -> list[str]:
        return [f'{kind} {name}' for (kind, _), name in self.items().items()]

    def identity(self, item: Item) -> Identity | None:
        """None when the server has no such object."""
        look: dict[str, Callable[[str], Identity | None]] = {
            EXPORT: self._export, LAYER: self._layer, SERVICE: self._service, TABLE: self._table}
        return look[item[0]](item[1])

    def _asked_by_id(self, path: str) -> dict | None:
        try:
            return self.admin.get(path)
        except ApiRefusal as refused:
            if refused.status == HTTPStatus.NOT_FOUND:
                return None
            raise

    def _export(self, identifier: str) -> Identity | None:
        export = self._asked_by_id(f'{ADMIN}/exports/{identifier}')
        if export is None or export['status'] == WITHDRAWN:
            return None
        return {'service': source_service(export), 'since': min((v['createdAt'] for v in export['versions']), default=None)}

    def _layer(self, identifier: str) -> Identity | None:
        holding = self.admin.every_item(f'{ADMIN}/services?connectionId={IMPORTED_DATA}&storageLayerId={identifier}')
        found = [layer_identity(service['serviceName'], layer) for service in holding
                 for layer in self.layers_of(service['serviceName']) if str(layer['storageLayerId']) == identifier]
        return found[0] if len(found) == 1 else {'services': len(holding)} if holding else None

    def _service(self, name: str) -> Identity | None:
        if self._asked_by_id(f'{ADMIN}/services/{name}/settings') is None:
            return None
        return {'layers': [layer['layerName'] for layer in self.layers_of(name)]}

    def _table(self, name: str) -> Identity | None:
        """By the import that made it: a table that was made again under this name has another one."""
        if name not in self.tables():
            return None
        reports = self.admin.get(f'{ADMIN}/import/reports?table={name}')['reports']
        making = [report for report in reports if report['loadMode'] != 'Append']
        return {'import': max(making, key=lambda report: report['startedAt'])['reportId'] if making else None}


def source_service(export: Mapping[str, dict]) -> str:
    return str(export['source'].get('serviceId', '')).removeprefix('svc-publish-')


def layer_identity(service: str, layer: Mapping[str, object]) -> Identity:
    return {'service': service, 'layer': layer['layerName'], 'table': layer['table']}


def remove_what_is_listed(inventory: Inventory, ledger: Ledger) -> list[str]:
    """Removes what the ledger lists, and returns what it had to leave and why."""
    left = []
    for kind in DELETED_AT:
        for item in [item for item in ledger.entries if item[0] == kind]:
            if reason := _remove(inventory, item, ledger.entries[item]):
                left.append(f'{kind} {item[1]}: {reason}')
            else:
                ledger.removed(item)
    return left


def _remove(inventory: Inventory, item: Item, noted: Identity) -> str | None:
    present = inventory.identity(item)
    if present is None:
        return None
    if present != noted:
        return f'it is not what this run made. Noted: {json.dumps(noted)}, now: {json.dumps(present)}'
    kind, identifier = item
    try:
        inventory.admin.send('DELETE', f'{DELETED_AT[kind]}/{identifier}')
    except ApiRefusal as refused:
        return None if refused.status == HTTPStatus.NOT_FOUND else str(refused)
    return None
