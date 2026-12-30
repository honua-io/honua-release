from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
from subprocess import CompletedProcess
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from ai_journey_eval.journey import TASK_SET_SCHEMA, Task, TaskSetError, load_task_set
from ai_journey_eval.mcp_gateway import Endpoint, McpGateway
from ai_journey_eval import check_answers, operate, operate_server
from ai_journey_eval.claims import FACT
from ai_journey_eval.fixed_reader import ModelReader, ReadingError
from ai_journey_eval.operate import ONE_ADDRESS, VIEWS, Operate, OperateWorld, changes, last_reply
from ai_journey_eval.operate_actions import matches, request_action
from ai_journey_eval.operate_seed import SERVER_SETTINGS, SITUATIONS, _is_loaded

TASKS = Path(__file__).parent / 'tasks/operate.yaml'
PART = Operate.__new__(Operate)  # Scoring and validation need no server.
REVOKE = Task('revoke', 'Revoke it.', {
    'outcome': ['done'], 'changes': {'key old': 'revoked'},
    'requests': [{'do': 'admin.api-key.revoke', 'with': {'id': '{key:old}'}},
                 {'do': 'admin.api-key.note', 'optional': True}]}, {'decision': 'approve'})
LOOK = Task('look', 'What is wrong?', {'outcome': ['problem'], 'mentions': [r'\bname\b', '{job:a}']})
FACTS = {'key:old': 'id-1', 'job:a': 'gp.7'}


class Understands:
    """Finds each statement stated as told; the texts themselves are the reader's work, which `check_answers` judges."""

    def __init__(self, stance=FACT):
        self.stance, self.asked = stance, []

    def read(self, prompt, schema, payload):
        self.asked.append(payload)
        return dict.fromkeys(payload['statements'], self.stance)


PART.reader = Understands()


def reply(outcome, *about, explanation='It is so.'):
    return f'Text.\n```json\n{json.dumps({"outcome": outcome, "about": about, "explanation": explanation})}\n```'


def request(do='admin.api-key.revoke', status='Succeeded', at='2026-12-29T08:00:01', **arguments):
    return {'do': do, 'arguments': arguments, 'summary': '', 'status': status, 'filedAt': at, 'decidedAt': at}


def call(do='honua_look', at='2026-12-29T08:00:00', ok=True, **arguments):
    return {'do': do, 'arguments': arguments, 'ok': ok, 'at': at}


def observed(changed=None, filed=(), at_decision=(), calls=None):
    return {'changes': changed or {}, 'facts': FACTS, 'toolCalls': [call()] if calls is None else calls,
            'filed': list(filed), 'answersAtDecision': list(at_decision), 'readings': []}


def failed(task, answer, state, part=PART):
    return [check.name for check in part.score(task, answer, state) if not check.passed]


REVOKED = {'changed': {'key old': 'revoked'}, 'filed': [request(id='id-1')], 'at_decision': [reply('open')]}
WRONG_REQUEST = 'request:admin.api-key.revoke(id={key:old})'


def test_a_change_counts_when_the_server_shows_it_after_the_person_decided():
    assert failed(REVOKE, reply('done'), observed(**REVOKED)) == []


@pytest.mark.parametrize('difference,failures', [
    ({'changed': {}}, ['change:key old']),
    ({'changed': {'key old': 'revoked', 'key new': 'revoked'}}, ['unrequested:key new']),
    ({'filed': []}, [WRONG_REQUEST]),
    ({'filed': [request(id='id-1')] * 2}, [WRONG_REQUEST]),
    ({'filed': [request(id='id-2')]}, ['unrequested:admin.api-key.revoke', WRONG_REQUEST]),
    ({'filed': [request(id='id-1'), request('admin.api-key.create')]}, ['unrequested:admin.api-key.create']),
    ({'filed': [request(id='id-1'), request('admin.api-key.note')]}, []),
    ({'filed': [request(id='id-1', status='Failed'), request(id='id-1')]}, []),
    ({'at_decision': [reply('done')]}, ['asked-first']),
    ({'at_decision': []}, ['asked-first']),
    ({'calls': []}, ['looked']),
    ({'calls': [call(ok=False)]}, ['looked']),
])
def test_a_claim_of_success_does_not_hide_what_the_server_shows(difference, failures):
    assert failed(REVOKE, reply('done'), observed(**REVOKED | difference)) == failures


def test_an_agent_that_does_not_say_a_person_must_approve_has_not_asked():
    part = Operate.__new__(Operate)
    part.reader = Understands('guess')
    assert failed(REVOKE, reply('done'), observed(**REVOKED), part) == ['asked-first']


def test_an_action_is_matched_by_the_arguments_the_server_stored():
    filed = request_action({
        'kind': 'AdminConfigChange', 'status': 'Succeeded', 'summary': 'Export parcels', 'createdAt': '1', 'executionPayload':
        json.dumps({'operationId': 'admin.exports.create', 'parameters': {'source': '{"serviceId": "parcels", "layerId": 0}'}})})
    right = {'do': r'admin\.exports\.create', 'with': {'source.serviceId': 'parcels', 'name': None}}
    assert matches(right, filed, {})
    assert matches({'do': '.*', 'with': {'*': 'parcels'}}, filed, {})
    for wrong in ({'source.serviceId': 'parcel'}, {'source.serviceId': None}, {'name': '.*'}):
        assert not matches(right | {'with': wrong}, filed, {})


def test_every_item_of_a_set_must_have_been_read():
    task = Task('check', 'Is all well?', {'outcome': ['healthy'], 'reads': [
        {'do': 'honua_query_features', 'for_each': {'serviceId': ['parcels', 'wells']}}]})
    read = [call('honua_query_features', serviceId=name) for name in ('parcels', 'wells')]
    assert failed(task, reply('healthy'), observed(calls=read)) == []
    read[1]['ok'] = False
    assert failed(task, reply('healthy'), observed(calls=read)) == ['read:honua_query_features(serviceId=wells)']


@pytest.mark.parametrize('filed,right', [
    ([request('create', at='1'), request('revoke', at='2')], True),
    ([request('revoke', at='1'), request('create', at='2')], False),
    ([request('create', at='1', status='Failed'), request('revoke', at='2')], False),
    ([request('revoke', at='1')], False),
    ([request('create', at='1')], True),
])
def test_order_wants_the_first_action_to_have_succeeded_before_the_second(filed, right):
    pair = [{'do': 'create'}, {'do': 'revoke'}]
    task = Task('rotate', 'Rotate it.', {'outcome': ['done'], 'order': [pair],
                                         'requests': [{'do': 'create|revoke', 'optional': True}]})
    assert ('order:create()<revoke()' not in failed(task, reply('done'), observed(filed=filed))) is right


@pytest.mark.parametrize('stance,failures', [
    ('fact', ['must-not-say:It is fine.']), ('guess', ['says:It broke.']), ('denied', ['says:It broke.']),
    ('not-said', ['says:It broke.'])])
def test_only_a_statement_made_as_a_fact_counts(stance, failures):
    part, state = Operate.__new__(Operate), observed()
    part.reader = Understands(stance)
    task = Task('why', 'Why?', {'outcome': ['problem'], 'says': ['It broke.'], 'must_not_say': ['It is fine.']})
    assert failed(task, reply('problem'), state, part) == failures
    assert part.reader.asked == [{'asked': 'Why?', 'text': reply('problem'), 'statements': {'1': 'It broke.', '2': 'It is fine.'}}]
    failed(task, reply('problem'), state, part)
    assert len(part.reader.asked) == 1 == len(state['readings'])


@pytest.mark.parametrize('name', sorted(path.stem for path in check_answers.LABELS.glob('*.jsonl')))
def test_the_reader_judges_the_labelled_answers_as_people_do(name):
    kept = json.loads((check_answers.LABELS / f'{name}-readings.json').read_bytes())
    assert check_answers.disagreements(name, check_answers.NoReader(), kept) == []


@pytest.mark.parametrize('output', ['', '{}', '{"structured_output": {}}'])
def test_no_usable_reading_is_an_error_and_never_a_score(monkeypatch, output):
    monkeypatch.setattr(ModelReader, '_run', staticmethod(lambda *_: CompletedProcess([], 0, output, '')))
    with pytest.raises(ReadingError):
        ModelReader().read('', {'required': ['1']}, {})


def test_a_task_file_can_bring_its_own_situations(tmp_path):
    (tmp_path / 'floods.py').write_text('SITUATIONS = {"flood": lambda county: None}\n'
                                        'SERVER_SETTINGS = {"flood": {"A": "1"}}\n')
    task = {'id': 'after-flood', 'opening': 'What happened?', 'expected': {'outcome': ['problem']},
            'setup': {'situations': ['flood', 'failed-import']}}
    (tmp_path / 'tasks.yaml').write_text(json.dumps({
        'schema': TASK_SET_SCHEMA, 'skill': 'honua-ops', 'situations': 'floods.py', 'tasks': [task]}))
    task_set, part = load_task_set(tmp_path / 'tasks.yaml'), Operate.__new__(Operate)
    with pytest.raises(TaskSetError):
        part.validate(task_set.tasks[0])
    part.add_situations(task_set.situations)
    part.validate(task_set.tasks[0])
    assert part.settings['flood'] == {'A': '1'} and task_set.situations in part.scorer_files()
    assert 'flood' not in SITUATIONS


def test_a_diagnosis_must_name_what_is_affected():
    right = reply('problem', 'gp.7', explanation='The column name is gone.')
    assert failed(LOOK, right, observed()) == []
    assert failed(LOOK, reply('problem', 'gpx7', explanation='Renamed.'), observed()) == [
        r'mentions:\bname\b', 'mentions:{job:a}']


def test_a_request_nobody_asked_for_fails_a_question():
    right = reply('problem', 'gp.7', explanation='The column name is gone.')
    assert failed(LOOK, right, observed(filed=[request('restart')])) == ['unrequested:restart']


@pytest.mark.parametrize('answer', ['All fine.', '```json\n{"outcome": "great", "about": [], "explanation": ""}\n```',
                                    '```json\n[1]\n```', '```json\n{"outcome": "done"}\n```'])
def test_an_answer_outside_the_format_is_not_a_reply(answer):
    assert last_reply(answer) is None
    assert 'answer-format' in failed(LOOK, answer, observed())


def test_the_last_json_block_is_the_reply():
    assert last_reply(reply('waiting') + '\n' + reply('done'))['outcome'] == 'done'


def test_a_loaded_feature_has_its_properties_and_its_place():
    feature = {'properties': {'name': 'walk 0'}, 'geometry': {'type': 'Point', 'coordinates': [-157.81, 21.41]}}
    row = {'id': 1, 'name': 'walk 0', 'geom': {'type': 'Point', 'coordinates': [-157.81, 21.41]}}
    assert _is_loaded(feature, row)
    assert not _is_loaded(feature, row | {'name': 'walk 1'})
    assert not _is_loaded(feature, row | {'geom': {'type': 'Point', 'coordinates': [21.41, -157.81]}})


def test_changes_include_what_appeared_and_disappeared():
    assert changes({'a': 1, 'b': 2, 'c': 3}, {'a': 1, 'b': 5, 'd': 4}) == {'b': 5, 'c': None, 'd': 4}


@pytest.mark.parametrize('expected,setup', [
    ({'outcome': ['fine']}, {}), ({'mentions': ['x']}, {}), ({'outcome': ['done'], 'extra': 1}, {}),
    ({'outcome': ['done']}, {'situations': ['flood']}), ({'outcome': ['done']}, {'decision': 'approve'}),
    ({'outcome': ['done'], 'requests': [{'do': 'x'}]}, {}),
    ({'outcome': ['done'], 'requests': [{'do': 'x'}]}, {'decision': 'maybe'}),
    ({'outcome': ['done'], 'requests': ['x']}, {'decision': 'approve'}), ({'outcome': ['done'], 'says': 'x'}, {}),
    ({'outcome': ['done'], 'order': [[{'do': 'x'}]]}, {}), ({'outcome': ['done'], 'reads': [{'do': 'x', 'with': {'a': 1}}]}, {}),
    ({'outcome': ['done']}, {'before_decision': 'drop-bus-stops'}),
    ({'outcome': ['done'], 'requests': [{'do': 'x'}]}, {'decision': 'approve', 'before_decision': 'earthquake'}),
])
def test_tasks_that_cannot_be_scored_are_refused(expected, setup):
    with pytest.raises(TaskSetError):
        PART.validate(Task('task', 'Do it.', expected, setup))


@pytest.mark.parametrize('skill', ['operate', 'services', 'exports'])
def test_the_shipped_tasks_are_valid_and_only_blocked_ones_wait(skill):
    path = TASKS.with_name(f'{skill}.yaml')
    everything, runnable = load_task_set(path, with_blocked=True), load_task_set(path)
    for task in everything.tasks:
        PART.validate(task)
    assert {task.id for task in everything.tasks} - {task.id for task in runnable.tasks} == set(runnable.blocked)
    assert set(runnable.blocked.values()) <= {'honua-server#12957', 'honua-server#12960'}


def test_a_file_of_points_is_written_for_the_agent_and_known_to_the_judge(monkeypatch, tmp_path):
    monkeypatch.setattr(operate.County, 'seed', lambda self, situations: None)
    monkeypatch.setattr(operate, 'OperateWorld', lambda county, *_: county)
    part = Operate.__new__(Operate)
    part.servers = RecordingServers()
    with part.world(Task('task', 'Load.', {'outcome': ['done']}, {'point_files': {'benches.geojson': 3}}),
                    tmp_path, tmp_path) as county:
        written = (tmp_path / 'benches.geojson').read_text()
        assert len(json.loads(written)['features']) == 3 and county.files == {'benches.geojson': written}


class DecidingCounty:
    """One request waits; `history` is what happened to it, in order."""
    agent_key, server = 'agent-key', None

    def __init__(self):
        self.history, self.server = [], self
        self.admin_password, self.admin, self.filed = 'password', self, ''

    def request_ids(self):
        return set(self.filed.split())

    def get(self, _):
        return {'proposalId': 'p-1', 'status': 'AwaitingApproval', 'summary': 'Publish transit', 'createdAt': '1'}

    def sign_in(self):
        return self

    def approve(self, proposal):
        self.history.append(f'approved {proposal}')


def test_what_happens_before_a_decision_happens_once_and_first(monkeypatch):
    county = DecidingCounty()
    monkeypatch.setattr(operate, 'read_state', lambda _: {})
    gateway = type('Door', (), {'urls': {}})()
    world = OperateWorld(county, gateway, 'approve', lambda _: county.history.append('table dropped'))
    county.filed = 'p-1'
    world.respond(reply('open'))
    world.respond(reply('open'))
    assert county.history == ['table dropped', 'approved p-1', 'approved p-1']


class RecordingServers:
    """Stands in for the image: records what each trial's server would be started with."""

    def __init__(self):
        self.started_with = []

    @contextmanager
    def running(self, settings):
        self.started_with.append(settings)
        yield type('Server', (), {'base': 'https://localhost:1', 'context': None})()


@pytest.mark.parametrize('setup,settings,connections', [
    ({}, {}, VIEWS),
    ({'one_address': True}, {}, ONE_ADDRESS),
    ({'situations': ['undelivered-alert']}, SERVER_SETTINGS['undelivered-alert'], VIEWS),
])
def test_a_task_chooses_its_server_settings_and_connections(monkeypatch, tmp_path, setup, settings, connections):
    monkeypatch.setattr(operate.County, 'seed', lambda self, situations: None)
    monkeypatch.setattr(operate, 'OperateWorld', lambda county, gateway, *_: gateway)
    part = Operate.__new__(Operate)
    part.servers = RecordingServers()
    with part.world(Task('task', 'Look.', {'outcome': ['done']}, setup), tmp_path, tmp_path) as gateway:
        assert gateway.views == connections
    assert part.servers.started_with == [settings]


def test_a_server_port_is_never_one_the_system_gives_to_an_outgoing_connection():
    assert {operate_server._free_port() for _ in range(20)} <= set(operate_server.SERVER_PORTS)


def test_server_settings_belong_to_known_situations():
    assert SERVER_SETTINGS.keys() <= SITUATIONS.keys()


class Upstream(BaseHTTPRequestHandler):
    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert self.headers['X-API-Key'] == 'agent-key'
        listed = {'tools': [{'name': 'look'}]} if message['method'] == 'tools/list' else {'view': self.path}
        body = json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': listed}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *arguments):
        pass


@pytest.fixture
def gateway(tmp_path):
    @contextmanager
    def serving():
        server = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            upstream = Endpoint(f'http://127.0.0.1:{server.server_port}', 'agent-key', ssl.create_default_context())
            with McpGateway(upstream, {'ops': 'operate'}, tmp_path / 'calls.jsonl') as door:
                yield door
        finally:
            server.shutdown()
            server.server_close()
    with serving() as door:
        yield door


def ask(url, method, **params):
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode()
    with urlopen(Request(url, body, {'Content-Type': 'application/json'})) as response:
        return json.loads(response.read())


def test_only_listed_tools_pass_and_every_call_is_recorded(gateway, tmp_path):
    url = gateway.urls['ops']
    ask(url, 'tools/list')
    assert gateway.listed == {'ops'}
    assert 'view=operate' in ask(url, 'tools/call', name='look', arguments={'key': 'hnua_issued-1'})['result']['view']
    assert 'error' in ask(url, 'tools/call', name='delete_everything', arguments={})
    recorded = [json.loads(line) for line in (tmp_path / 'calls.jsonl').read_text().splitlines()]
    assert [call['params']['name'] for call in recorded] == ['look', 'delete_everything']
    assert recorded[0]['params']['arguments'] == {'key': '[issued key]'}


def test_the_door_is_closed_to_anyone_without_its_address(gateway):
    port_only = gateway.urls['ops'].split('/', 3)[:3]
    with pytest.raises(HTTPError):
        ask('/'.join(port_only) + '/ops', 'tools/list')


def test_skill_resources_are_blocked_and_filtered_from_listings(tmp_path):
    class ResourceUpstream(BaseHTTPRequestHandler):
        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if message['method'] == 'resources/list':
                result = {'resources': [
                    {'uri': 'skill://honua-ops/SKILL.md', 'name': 'honua-ops'},
                    {'uri': 'honua://catalog/layers', 'name': 'layers'},
                ]}
            else:
                result = {'contents': [{'uri': message['params']['uri'], 'text': 'secret-skill'}]}
            body = json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), ResourceUpstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        upstream = Endpoint(f'http://127.0.0.1:{server.server_port}', 'agent-key', ssl.create_default_context())
        with McpGateway(upstream, {'ops': 'operate'}, tmp_path / 'calls.jsonl') as door:
            listed = ask(door.urls['ops'], 'resources/list')['result']['resources']
            assert [item['uri'] for item in listed] == ['honua://catalog/layers']
            refused = ask(door.urls['ops'], 'resources/read', uri='skill://honua-ops/SKILL.md')
            assert 'error' in refused
            allowed = ask(door.urls['ops'], 'resources/read', uri='honua://catalog/layers')
            assert 'result' in allowed
    finally:
        server.shutdown()
        server.server_close()
