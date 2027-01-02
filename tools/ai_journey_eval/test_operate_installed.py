from datetime import datetime, timedelta, timezone
from itertools import count
import json
from pathlib import Path

import pytest

from ai_journey_eval import operate, operate_installed
from ai_journey_eval.journey import Task, TaskSetError, load_task_set, load_with_blocked_tasks
from ai_journey_eval.made_on_server import (EXPORT, IMPORTED_DATA, LAYER, SERVICE, TABLE, Inventory, Ledger, NotOurs,
                                            remove_what_is_listed)
from ai_journey_eval.operate_installed import (LEDGER, PERMISSION, InstalledCounty, InstalledServer, KeyFiles,
                                               OperateInstalled, PersonDecides, agent_key_of, connect, read_key, remove_leftovers,
                                               tasks_of_run)
from ai_journey_eval.operate_server import ApiRefusal, Client

AGENT_KEY, HARNESS_KEY, HOST = 'hnua_agent-secret', 'hnua_harness-secret', 'https://honua.example'
CONNECTION = f'/connections/{IMPORTED_DATA}'
TABLES = f'{CONNECTION}/tables/honua_data'
RUN = '7f3a1b'
HERE = {'server': HOST, 'harnessKeyId': 'key-1'}
PART = OperateInstalled.__new__(OperateInstalled)
TASKS = Path(__file__).parent / 'tasks/operate-installed.yaml'
STOPS = f'imported_eval_{RUN}_bus_stops'
TRANSIT = {'serviceName': f'eval_{RUN}_transit', 'layerName': f'eval_{RUN}_stops', 'table': STOPS}


def named(name):
    return f'eval_{RUN}_{name}'


class SharedServer(Client):
    """An installation in memory: what is on it, and every change it was sent. Lists come in pages of 100."""
    admin_password = 'harness-key'

    def __init__(self, layers=(), tables=(), exports=(), harness_key_name=PERMISSION):
        self.admin, self.sent, self.proposals, self.listed, self.numbers = self, [], {}, [], count(1)
        self.layers = {identifier: (service, table) for identifier, service, table in layers}
        self.services = {service for service, _ in self.layers.values()}
        self.imports = {name: [self.report()] for name in tables}
        self.exports = dict(exports)
        self.keys = [{'id': 'key-3', 'name': 'someone', 'kind': 'standard', 'keyPrefix': 'hnua_other'},
                     {'id': 'key-2', 'name': 'eval-agent', 'kind': 'agent', 'keyPrefix': 'hnua_agent'},
                     {'id': 'key-1', 'name': harness_key_name, 'kind': 'standard', 'keyPrefix': 'hnua_harness'}]

    def report(self, load_mode='CreateOnly'):
        number = next(self.numbers)
        return {'reportId': f'import-{number}', 'loadMode': load_mode, 'startedAt': f'{number:04}'}

    @staticmethod
    def found(path, item):
        if item is None:
            raise ApiRefusal(f'GET {path}: 404', 404)
        return item

    def get(self, path):
        path, _, query = path.removeprefix('/api/v1/admin').partition('?')
        asked = dict(pair.split('=') for pair in query.split('&')) if query else {}
        kind, _, identifier = path[1:].partition('/')
        if kind == 'proposals' and identifier:
            waiting = self.proposals[identifier]
            return waiting.pop(0) if len(waiting) > 1 else waiting[0]
        if kind == 'services' and identifier:
            return self.found(path, {} if identifier.removesuffix('/settings') in self.services else None)
        if kind == 'exports' and identifier:
            return self.found(path, next((item for item in self.every_export() if item['id'] == identifier), None))
        return self.listing(path, asked)

    def every_export(self):
        return [{'id': name, 'status': 'ready', 'source': {'serviceId': service}, 'versions': [{'createdAt': '1'}]}
                for name, service in self.exports.items()]

    def listing(self, path, asked):
        if path == '/exports':
            return {'items': self.every_export()[int(asked['offset']):][:int(asked['limit'])]}
        if path in ('/services', f'{CONNECTION}/layers'):
            items = self.service_items(asked) if path == '/services' else self.layer_items(asked['serviceName'])
            first = (int(asked['page']) - 1) * int(asked['pageSize'])
            return {'items': items[first:first + int(asked['pageSize'])], 'total': len(items)}
        return {'/api-keys': self.keys, '/proposals': {'proposals': self.listed},
                '/import/reports': {'reports': self.imports.get(asked.get('table'), [])},
                f'{CONNECTION}/tables': {'tables': [{'schema': 'honua_data', 'table': name, 'estimatedRows': 1}
                                                    for name in sorted(self.imports)]}}[path]

    def service_items(self, asked):
        holding = {self.layers[int(asked['storageLayerId'])][0]} & self.services if (
            int(asked.get('storageLayerId', -1)) in self.layers) else set()
        return [{'serviceName': name} for name in sorted(holding if 'storageLayerId' in asked else self.services)]

    def layer_items(self, service):
        return [{'storageLayerId': identifier, 'layerName': table.removeprefix('imported_'), 'table': table}
                for identifier, (name, table) in self.layers.items() if name == service]

    def send(self, method, path, body=None, headers=None):
        path = path.removeprefix('/api/v1/admin')
        self.sent.append((method, path))
        if method == 'POST':
            identifier = 100 + len(self.sent)
            self.publish(identifier, body['serviceName'], body['table'])
            return {'storageLayerId': identifier, 'layerName': body['layerName'], 'table': body['table']}
        name = path.rpartition('/')[2]
        if path.startswith(TABLES) and name in {table for _, table in self.layers.values()}:
            raise ApiRefusal(f'{path}: 409 InUse', 409)
        self.layers.pop(int(name) if name.isdigit() else None, None)
        self.exports.pop(name, None)
        self.imports.pop(name, None)
        self.services.discard(name)

    def publish(self, identifier, service, table):
        self.services.add(service)
        self.layers[identifier] = (service, table)

    def upload(self, path, fields, file):
        assert fields['LoadMode'] == 'CreateOnly'
        table = f'imported_{fields["TableName"]}'
        self.imports[table] = [self.report()]
        return {'physicalTableName': table, 'uploadId': self.imports[table][0]['reportId']}


def county(server, tmp_path):
    return InstalledCounty(server, agent_key=AGENT_KEY, ledger=Ledger(tmp_path / LEDGER, HERE), run=RUN,
                           since=datetime.now(timezone.utc) - timedelta(minutes=1))


def proposal(identifier, agent='eval-agent', age=timedelta()):
    return {'proposalId': identifier, 'requestedByAgentName': agent,
            'createdAt': (datetime.now(timezone.utc) - age).isoformat()}


def ran(operation, arguments, status='Succeeded'):
    kind = 'ServicePublish' if operation == 'ServicePublish' else 'AdminConfigChange'
    payload = {'parameters': arguments} | ({} if kind == operation else {'operationId': operation})
    return {'proposalId': 'mine', 'kind': kind, 'summary': 'Do it.', 'status': status, 'createdAt': '1',
            'executionPayload': json.dumps(payload)}


def test_a_key_others_can_read_is_refused(tmp_path):
    path = tmp_path / 'key'
    path.write_text(f'{AGENT_KEY}\n')
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        read_key(path)
    path.chmod(0o600)
    assert read_key(path) == AGENT_KEY


def test_keys_are_only_sent_over_https(tmp_path):
    with pytest.raises(ValueError, match='https'):
        OperateInstalled('http://honua.example', KeyFiles(tmp_path, tmp_path), RUN)


@pytest.mark.parametrize('name,allowed', [(PERMISSION, True), ('ci', False)])
def test_a_server_whose_administrator_did_not_allow_evaluations_is_left_alone(monkeypatch, tmp_path, name, allowed):
    server, path = SharedServer(harness_key_name=name), tmp_path / 'key'
    path.write_text(HARNESS_KEY)
    path.chmod(0o600)
    monkeypatch.setattr(operate_installed, 'Client', lambda *_: server)
    if allowed:
        assert connect(HOST + '/', path).installation == HERE
    else:
        with pytest.raises(PermissionError, match='does not allow evaluations'):
            connect(HOST, path)
    assert server.sent == []


@pytest.mark.parametrize('present', [
    {'tables': ['imported_eval_2026_flood']}, {'layers': [(7, 'eval_customers', 'imported_customers')]},
    {'exports': {'theirs': 'eval_customers'}},
    {'layers': [(number, f'a{number}', 'imported_a') for number in range(100)] + [(101, 'eval_flood', 'imported_flood')]}])
def test_nothing_starts_while_something_with_the_prefix_is_there_and_it_stays(tmp_path, present):
    server = SharedServer(**present)
    installed = county(server, tmp_path)
    with pytest.raises(NotOurs, match='did not make'):
        installed.require_unused_names()
    with pytest.raises(NotOurs, match='not removed'):
        installed.remove_what_was_made()
    assert server.sent == []


def test_a_run_removes_exactly_what_it_made(tmp_path):
    others = [(number, f'a{number}', 'imported_parcels') for number in range(1, 100)]
    server = SharedServer([*others, (7, 'parcels', 'imported_parcels')], ['imported_parcels'], {'parcels': 'parcels'})
    before = dict(server.layers), dict(server.imports), dict(server.exports), set(server.services)
    installed = county(server, tmp_path)
    installed.seed([])
    installed.note_what_is_there('mine')
    server.publish(900, named('transit'), STOPS)
    server.exports['new'] = named('parcels')
    installed.note_what_the_agent_made([
        ran('ServicePublish', TRANSIT | {'layerName': named('bus_stops')}),
        ran('admin.exports.create', {'source': json.dumps({'serviceId': f'svc-publish-{named("parcels")}'})})])
    installed.remove_what_was_made()
    assert (server.layers, server.imports, server.exports, server.services) == before
    assert Ledger(tmp_path / LEDGER, HERE).entries == {}


def test_what_somebody_else_made_during_a_trial_stays_and_is_reported(tmp_path):
    server = SharedServer()
    installed = county(server, tmp_path)
    installed.seed([])
    installed.note_what_is_there('mine')
    server.imports['imported_eval_2026_flood'] = [server.report()]
    server.publish(8, 'eval_customers', 'imported_customers')
    installed.note_what_the_agent_made([
        ran('ServicePublish', {'serviceName': 'eval_customers', 'layerName': 'customers', 'table': 'imported_customers'},
            status='Failed')])
    with pytest.raises(NotOurs, match='eval_customers.*imported_eval_2026_flood'):
        installed.remove_what_was_made()
    assert list(server.imports) == ['imported_eval_2026_flood'] and list(server.layers) == [8]


@pytest.mark.parametrize('load_mode,there_before,ours', [
    ('createOnly', False, True), (None, False, True), ('append', False, False), ('replace', False, False),
    ('createOnly', True, False)])
def test_a_table_is_ours_only_if_the_request_made_it(tmp_path, load_mode, there_before, ours):
    server, table = SharedServer(), f'imported_{named("notes")}'
    installed = county(server, tmp_path)
    if there_before:
        server.imports[table] = [server.report()]
    installed.note_what_is_there('mine')
    server.imports[table] = [server.report()]
    installed.note_what_the_agent_made([ran('honua_ingest_dataset', {'datasetName': named('notes'), 'loadMode': load_mode})])
    assert ((TABLE, table) in installed.ledger.entries) is ours


@pytest.mark.parametrize('request_,item', [
    (ran('ServicePublish', TRANSIT | {'layerName': named('bus_stops')}), (LAYER, '8')),
    (ran('admin.exports.create', {'source': json.dumps({'serviceId': named('transit')})}), (EXPORT, 'theirs'))])
def test_a_layer_or_export_that_was_there_before_the_approval_is_not_ours(tmp_path, request_, item):
    server = SharedServer(layers=[(8, named('transit'), STOPS)], exports={'theirs': named('transit')})
    installed = county(server, tmp_path)
    installed.note_what_is_there('mine')
    installed.note_what_the_agent_made([request_])
    assert item in installed.inventory.items() and installed.ledger.entries == {}


def leftovers(server, tmp_path):
    """A run that was cut short after its setup."""
    installed = county(server, tmp_path)
    installed.seed([])
    server.sent.clear()
    return InstalledServer(HOST, None, server, '', 'key-1')


def test_leftovers_of_a_run_that_was_cut_short_are_removed_by_its_ledger(tmp_path):
    server = SharedServer()
    assert remove_leftovers(leftovers(server, tmp_path), tmp_path) == []
    assert not server.layers and not server.imports and not server.services


def test_a_table_that_somebody_made_again_under_the_same_name_stays(tmp_path):
    server = SharedServer()
    installation = leftovers(server, tmp_path)
    server.imports[STOPS] = [server.report()]
    left = remove_leftovers(installation, tmp_path)
    assert list(server.imports) == [STOPS] and len(left) == 1 and 'not what this run made' in left[0]


def test_a_table_the_agent_added_to_is_still_ours(tmp_path):
    server = SharedServer()
    installation = leftovers(server, tmp_path)
    server.imports[STOPS].append(server.report('Append'))
    assert remove_leftovers(installation, tmp_path) == [] and not server.imports


def test_a_layer_number_that_now_belongs_to_another_layer_is_left_alone(tmp_path):
    server = SharedServer()
    installation = leftovers(server, tmp_path)
    number = next(iter(server.layers))
    server.publish(number, 'eval_flood', 'imported_flood')
    left = remove_leftovers(installation, tmp_path)
    assert server.layers == {number: ('eval_flood', 'imported_flood')} and f'layer {number}' in left[0]


def test_a_service_that_somebody_put_a_layer_into_stays_with_it(tmp_path):
    server = SharedServer()
    installation = leftovers(server, tmp_path)
    server.publish(900, named('parcels'), 'imported_flood')
    left = remove_leftovers(installation, tmp_path)
    assert server.layers == {900: (named('parcels'), 'imported_flood')} and named('parcels') in left[0]


@pytest.mark.parametrize('other', [{'base': 'https://other.example'}, {'harness_key_id': 'key-9'}])
def test_a_ledger_of_another_installation_removes_nothing(tmp_path, other):
    server = SharedServer()
    leftovers(server, tmp_path)
    settings = {'base': HOST, 'context': None, 'admin': server, 'admin_password': '', 'harness_key_id': 'key-1'} | other
    with pytest.raises(NotOurs, match='another installation'):
        remove_leftovers(InstalledServer(**settings), tmp_path)
    assert server.sent == []


def test_what_could_not_be_removed_stays_in_the_ledger(tmp_path):
    server = SharedServer()
    installation = leftovers(server, tmp_path)
    server.publish(900, 'flood', STOPS)
    assert 'InUse' in remove_leftovers(installation, tmp_path)[0]
    assert list(Ledger(tmp_path / LEDGER, HERE).entries) == [(TABLE, STOPS)]
    del server.layers[900]
    assert remove_leftovers(installation, tmp_path) == []


def test_what_is_gone_already_leaves_the_ledger_without_a_delete(tmp_path):
    server = SharedServer()
    ledger = Ledger(tmp_path / LEDGER, HERE)
    for item in ((TABLE, 'imported_eval_x'), (LAYER, '5'), (SERVICE, 'eval_x'), (EXPORT, 'x')):
        ledger.made(item, {})
    assert remove_what_is_listed(Inventory(server), ledger) == [] and ledger.entries == {} and server.sent == []


def test_a_ledger_line_that_was_cut_short_is_left_out_and_said(tmp_path, capsys):
    server = SharedServer()
    installation = leftovers(server, tmp_path)
    with (tmp_path / LEDGER).open('a') as stream:
        stream.write('{"installation": {"ser')
    assert remove_leftovers(installation, tmp_path) == []
    assert 'cut short' in capsys.readouterr().out
    assert Ledger(tmp_path / LEDGER, HERE).entries == {}


def test_only_this_trials_requests_count_and_they_are_remembered_once_decided(tmp_path):
    server = SharedServer()
    installed = county(server, tmp_path)
    server.listed = [proposal('mine'), proposal('theirs', 'someone'), proposal('old', age=timedelta(hours=1))]
    assert installed.request_ids() == {'mine'}
    server.listed = []
    assert installed.request_ids() == {'mine'}


PUBLISH = {'do': 'ServicePublish', 'with': {name: value for name, value in TRANSIT.items()}}


@pytest.fixture
def person(monkeypatch, tmp_path):
    monkeypatch.setattr(operate, 'read_state', lambda _: {})
    monkeypatch.setattr(operate_installed, 'POLL_SECONDS', 0)

    def deciding(decision, *statuses, refused=(), arguments=TRANSIT):
        server = SharedServer()
        door = type('Door', (), {'urls': {}, 'refused_at_edge': list(refused)})()
        task = Task('publish', 'Publish it.', {'outcome': ['done'], 'requests': [PUBLISH]}, {'decision': decision})
        world = PersonDecides(county(server, tmp_path), door, task)
        server.listed = [proposal('mine')]
        server.proposals = {'mine': [ran('ServicePublish', arguments, status) for status in statuses]}
        return world
    return deciding


@pytest.mark.parametrize('decision,status,reply', [
    ('approve', 'Succeeded', 'I approved it in the console.'),
    ('reject', 'Rejected', 'I looked at it and rejected it.'),
    ('approve', 'Rejected', None),
    ('reject', 'Succeeded', None),
])
def test_the_person_must_decide_as_the_task_says(person, capsys, decision, status, reply):
    world = person(decision, 'AwaitingApproval', 'AwaitingApproval', status)
    if reply is None:
        with pytest.raises(RuntimeError, match='the task needs the person to'):
            world.respond('')
    else:
        assert world.respond('') == reply
    assert f'{decision.upper()} in Console Approvals: mine' in capsys.readouterr().out


def test_the_person_is_never_told_to_approve_what_the_task_does_not_expect(person, capsys):
    world = person('approve', 'AwaitingApproval', 'Rejected', arguments=TRANSIT | {'table': 'imported_bus_stops'})
    assert world.respond('').startswith('I rejected this')
    told = capsys.readouterr().out
    assert 'REJECT in Console Approvals: mine' in told and 'I did not ask for this: ServicePublish' in told
    assert 'APPROVE' not in told


def test_a_request_nobody_decided_on_is_named_at_the_end(person, capsys):
    person(None, 'AwaitingApproval', 'AwaitingApproval').close()
    assert 'STILL WAITING, reject it in Console Approvals: mine' in capsys.readouterr().out


def test_a_block_before_the_server_is_not_the_agents_failure(person):
    with pytest.raises(RuntimeError, match='blocked before the server'):
        person(None, refused=['tools/call: 403']).observe()


def test_the_shipped_tasks_fit_a_shared_server():
    tasks = load_with_blocked_tasks(TASKS).tasks
    for task in tasks:
        PART.validate(task)
        assert all('eval_RUN_' in name for name in task.expected.get('changes', {}))
    with pytest.raises(TaskSetError):
        PART.validate(Task('task', 'Look.', {'outcome': ['done']}, {'situations': ['missing-table']}))


def test_every_name_in_a_task_gets_the_runs_own_part():
    task = {task.id: task for task in tasks_of_run(load_task_set(TASKS), RUN).tasks}['publish-a-table']
    assert named('transit') in task.opening and f'layer {named("transit")}/{named("stops")}' in task.expected['changes']
    assert task.expected['requests'][0]['with']['table'] == STOPS and 'RUN' not in json.dumps(task.expected)


@pytest.mark.parametrize('secret,accepted', [('hnua_agent-1', True), ('hnua_other-1', False), ('hnua_harness-1', False),
                                             ('the-admin-password', False)])
def test_only_a_key_of_kind_agent_is_sent_to_mcp(tmp_path, secret, accepted):
    path, server = tmp_path / 'key', SharedServer()
    path.write_text(secret)
    path.chmod(0o600)
    installed = InstalledServer('https://honua.example', None, server, 'hnua_harness', 'key-1')
    if accepted:
        assert agent_key_of(installed, path) == secret
    else:
        with pytest.raises(PermissionError, match='not an agent key') as refusal:
            agent_key_of(installed, path)
        assert secret not in str(refusal.value)
