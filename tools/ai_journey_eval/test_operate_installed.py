from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from ai_journey_eval import operate, operate_installed
from ai_journey_eval.journey import Task, TaskSetError, load_task_set
from ai_journey_eval.operate_installed import (EXPORT, LAYER, LEDGER, PERMISSION, TABLE, InstalledCounty, InstalledServer,
                                               Ledger, NotOurs, OperateInstalled, PersonDecides, connect, read_key,
                                               remove_leftovers)

AGENT_KEY, HARNESS_KEY, HOST = 'hnua_agent-secret', 'hnua_harness-secret', 'https://honua.example'
CONNECTION = '/connections/' + operate_installed.IMPORTED_DATA
TABLES = f'{CONNECTION}/tables/honua_data'
PART = OperateInstalled.__new__(OperateInstalled)


class SharedServer:
    """An installation in memory: what is on it, and every change it was sent."""
    admin_password = 'harness-key'

    def __init__(self, layers=(), tables=(), exports=(), harness_key_name=PERMISSION):
        self.admin, self.sent, self.proposals, self.listed = self, [], {}, []
        self.layers = {identifier: (service, table) for identifier, service, table in layers}
        self.tables, self.exports = set(tables), dict(exports)
        self.keys = [{'name': 'someone', 'keyPrefix': 'hnua_other'}, {'name': 'eval-agent', 'keyPrefix': 'hnua_agent'},
                     {'name': harness_key_name, 'keyPrefix': 'hnua_harness'}]

    def get(self, path):
        path = path.removeprefix('/api/v1/admin')
        if path.startswith('/proposals/'):
            return self.proposals[path.removeprefix('/proposals/')].pop(0)
        if '/layers?serviceName=' in path:
            name = path.partition('=')[2]
            return {'items': [{'storageLayerId': identifier, 'layerName': name, 'table': table}
                              for identifier, (service, table) in self.layers.items() if service == name]}
        return {'/api-keys': self.keys, '/proposals': {'proposals': self.listed},
                '/services': {'items': [{'serviceName': name} for name in sorted({s for s, _ in self.layers.values()})]},
                '/exports': {'items': [{'id': name, 'status': 'ready', 'source': {'serviceId': service}}
                                       for name, service in self.exports.items()]},
                f'{CONNECTION}/tables': {'tables': [{'schema': 'honua_data', 'table': name, 'estimatedRows': 1}
                                                    for name in sorted(self.tables)]}}[path]

    def send(self, method, path, body=None):
        path = path.removeprefix('/api/v1/admin')
        self.sent.append((method, path))
        if method == 'POST':
            identifier = 100 + len(self.sent)
            self.layers[identifier] = (body['serviceName'], body['table'])
            return {'storageLayerId': identifier}
        name = path.rpartition('/')[2]
        self.layers.pop(int(name) if name.isdigit() else None, None)
        self.exports.pop(name, None)
        self.tables.discard(name)

    def upload(self, path, fields, file):
        assert fields['LoadMode'] == 'CreateOnly'
        self.tables.add(f'imported_{fields["TableName"]}')


def county(server, tmp_path):
    return InstalledCounty(server, agent_key=AGENT_KEY, ledger=Ledger(tmp_path / LEDGER, HOST),
                           since=datetime.now(timezone.utc) - timedelta(minutes=1))


def proposal(identifier, agent='eval-agent', age=timedelta()):
    return {'proposalId': identifier, 'requestedByAgentName': agent,
            'createdAt': (datetime.now(timezone.utc) - age).isoformat()}


def ran(operation, arguments, status='Succeeded'):
    kind = 'ServicePublish' if operation == 'ServicePublish' else 'AdminConfigChange'
    payload = {'parameters': arguments} | ({} if kind == operation else {'operationId': operation})
    return {'kind': kind, 'summary': '', 'status': status, 'createdAt': '1', 'executionPayload': json.dumps(payload)}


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
        OperateInstalled('http://honua.example', tmp_path, tmp_path)


@pytest.mark.parametrize('name,allowed', [(PERMISSION, True), ('ci', False)])
def test_a_server_whose_administrator_did_not_allow_evaluations_is_left_alone(monkeypatch, tmp_path, name, allowed):
    server, path = SharedServer(harness_key_name=name), tmp_path / 'key'
    path.write_text(HARNESS_KEY)
    path.chmod(0o600)
    monkeypatch.setattr(operate_installed, 'Client', lambda *_: server)
    if allowed:
        assert connect(HOST + '/', path).base == HOST
    else:
        with pytest.raises(PermissionError, match='does not allow evaluations'):
            connect(HOST, path)
    assert server.sent == []


@pytest.mark.parametrize('present', [
    {'tables': ['imported_eval_2026_flood']}, {'layers': [(7, 'eval_customers', 'imported_customers')]},
    {'exports': {'theirs': 'eval_customers'}}])
def test_nothing_starts_while_something_with_the_prefix_is_there_and_it_stays(tmp_path, present):
    server = SharedServer(**present)
    installed = county(server, tmp_path)
    with pytest.raises(NotOurs, match='did not make'):
        installed.require_unused_names()
    with pytest.raises(NotOurs, match='not made by this run'):
        installed.remove_what_was_made()
    assert server.sent == []


def test_a_run_removes_exactly_what_it_made(tmp_path):
    server = SharedServer(layers=[(7, 'parcels', 'imported_parcels')], tables=['imported_parcels'],
                          exports={'parcels': 'parcels'})
    installed = county(server, tmp_path)
    installed.seed([])
    server.layers[8] = ('eval_transit', 'imported_eval_bus_stops')
    server.exports['eval-parcels'] = 'eval_parcels'
    installed.note_what_the_agent_made([
        ran('ServicePublish', {'serviceName': 'eval_transit', 'table': 'imported_eval_bus_stops'}),
        ran('admin.exports.create', {'source': '{"serviceId": "svc-publish-eval_parcels"}'})])
    installed.remove_what_was_made()
    assert (server.layers, server.tables, server.exports) == (
        {7: ('parcels', 'imported_parcels')}, {'imported_parcels'}, {'parcels': 'parcels'})
    assert Ledger(tmp_path / LEDGER, HOST).entries == []


def test_what_somebody_else_made_during_a_trial_stays_and_is_reported(tmp_path):
    server = SharedServer()
    installed = county(server, tmp_path)
    installed.seed([])
    server.tables.add('imported_eval_2026_flood')
    server.layers[8] = ('eval_customers', 'imported_customers')
    installed.note_what_the_agent_made([
        ran('ServicePublish', {'serviceName': 'eval_customers', 'table': 'imported_customers'}, status='Failed')])
    with pytest.raises(NotOurs, match='eval_customers.*imported_eval_2026_flood'):
        installed.remove_what_was_made()
    assert server.tables == {'imported_eval_2026_flood'} and list(server.layers) == [8]


def test_leftovers_of_a_run_that_was_cut_short_are_removed_by_its_ledger(tmp_path):
    server = SharedServer(layers=[(7, 'eval_a', 'imported_a'), (8, 'eval_a', 'imported_a')],
                          tables=['imported_eval_a', 'imported_eval_b'], exports={'x': 'eval_a', 'y': 'eval_a'})
    (tmp_path / 'trials/one').mkdir(parents=True)
    ledger = Ledger(tmp_path / 'trials/one' / LEDGER, HOST)
    for kind, identifier in ((TABLE, 'imported_eval_a'), (LAYER, 7), (EXPORT, 'x'), (LAYER, 9)):
        ledger.made(kind, identifier)
    remove_leftovers(InstalledServer(HOST, None, server, ''), tmp_path)
    assert server.sent == [('DELETE', '/exports/x'), ('DELETE', f'{CONNECTION}/layers/7'),
                           ('DELETE', f'{TABLES}/imported_eval_a')]
    with pytest.raises(NotOurs, match='belongs to'):
        ledger.made(LAYER, 8)
        remove_leftovers(InstalledServer('https://other.example', None, server, ''), tmp_path)
    assert 8 in server.layers


def test_only_this_trials_requests_count_and_they_are_remembered_once_decided(tmp_path):
    server = SharedServer()
    installed = county(server, tmp_path)
    server.listed = [proposal('mine'), proposal('theirs', 'someone'), proposal('old', age=timedelta(hours=1))]
    assert installed.request_ids() == {'mine'}
    server.listed = []
    assert installed.request_ids() == {'mine'}


@pytest.fixture
def person(monkeypatch, tmp_path):
    monkeypatch.setattr(operate, 'read_state', lambda _: {})
    monkeypatch.setattr(operate_installed, 'POLL_SECONDS', 0)

    def deciding(decision, *statuses, refused=()):
        server = SharedServer()
        door = type('Door', (), {'urls': {}, 'refused_at_edge': list(refused)})()
        world = PersonDecides(county(server, tmp_path), door, decision)
        server.listed = [proposal('mine')]
        filed = {'proposalId': 'mine', 'summary': 'Publish eval_transit', 'createdAt': '1', 'kind': 'ServicePublish'}
        server.proposals = {'mine': [filed | {'status': status} for status in statuses]}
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


def test_a_request_nobody_decided_on_is_named_at_the_end(person, capsys):
    person(None, 'AwaitingApproval', 'AwaitingApproval').close()
    assert 'STILL WAITING, reject it in Console Approvals: mine' in capsys.readouterr().out


def test_a_block_before_the_server_is_not_the_agents_failure(person):
    with pytest.raises(RuntimeError, match='blocked before the server'):
        person(None, refused=['tools/call: 403']).observe()


def test_the_shipped_tasks_fit_a_shared_server():
    tasks = load_task_set(Path(__file__).parent / 'tasks/operate-installed.yaml', with_blocked=True).tasks
    for task in tasks:
        PART.validate(task)
        assert all('eval_' in name for name in task.expected.get('changes', {}))
    with pytest.raises(TaskSetError):
        PART.validate(Task('task', 'Look.', {'outcome': ['done']}, {'situations': ['missing-table']}))
