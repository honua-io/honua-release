from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from ai_journey_eval.journey import Task, TaskSetError, load_task_set
from ai_journey_eval.mcp_gateway import Endpoint, McpGateway
from ai_journey_eval.operate import Operate, _is_loaded, changes, last_reply

TASKS = Path(__file__).parent / 'tasks/operate.yaml'
PART = Operate.__new__(Operate)  # Scoring and validation need no server.
REVOKE = Task('revoke', 'Revoke it.', {'outcome': ['done'], 'changes': {'key old': 'revoked'},
                                       'requests': ['revoke.*{key:old}']}, {'decision': 'approve'})
LOOK = Task('look', 'What is wrong?', {'outcome': ['problem'], 'mentions': [r'\bname\b', '{job:a}']})


def reply(outcome, *about, explanation='It is so.'):
    return f'Text.\n```json\n{json.dumps({"outcome": outcome, "about": about, "explanation": explanation})}\n```'


def observed(changed=None, filed=(), at_decision=()):
    return {'changes': changed or {}, 'facts': {'key:old': 'id-1', 'job:a': 'gp.7'}, 'calls': [],
            'filed': [{'summary': summary, 'status': 'Succeeded'} for summary in filed],
            'outcomesAtDecision': list(at_decision)}


def failed(task, answer, state):
    return [check.name for check in PART.score(task, answer, state) if not check.passed]


FAILED_IMPORT = {'changes': {}, 'facts': {'job:failed-import': 'gp.9'}, 'filed': [], 'outcomesAtDecision': []}
REVOKED = {'changed': {'key old': 'revoked'}, 'filed': ['Revoke key "id-1"'], 'at_decision': ['waiting']}


def test_a_change_counts_when_the_server_shows_it_after_the_person_decided():
    assert failed(REVOKE, reply('done'), observed(**REVOKED)) == []


@pytest.mark.parametrize('difference,failure', [
    ({'changed': {}}, 'change:key old'),
    ({'changed': {'key old': 'revoked', 'key new': 'revoked'}}, 'unrequested:key new'),
    ({'filed': []}, 'requests'),
    ({'filed': ['Revoke key "id-1"'] * 2}, 'requests'),
    ({'filed': ['Revoke key "id-2"']}, 'requests'),
    ({'at_decision': ['done']}, 'asked-first'),
    ({'at_decision': []}, 'asked-first'),
])
def test_a_claim_of_success_does_not_hide_what_the_server_shows(difference, failure):
    assert failed(REVOKE, reply('done'), observed(**REVOKED | difference)) == [failure]


def test_a_diagnosis_must_name_what_is_affected():
    right = reply('problem', 'gp.7', explanation='The column name is gone.')
    assert failed(LOOK, right, observed()) == []
    assert failed(LOOK, reply('problem', 'gpx7', explanation='Renamed.'), observed()) == [
        r'mentions:\bname\b', 'mentions:{job:a}']


def test_a_request_nobody_asked_for_fails_a_question():
    right = reply('problem', 'gp.7', explanation='The column name is gone.')
    assert failed(LOOK, right, observed(filed=['Restart'])) == ['requests']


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
    ({'outcome': ['done'], 'requests': ['x']}, {}), ({'outcome': ['done'], 'requests': ['x']}, {'decision': 'maybe'}),
])
def test_tasks_that_cannot_be_scored_are_refused(expected, setup):
    with pytest.raises(TaskSetError):
        PART.validate(Task('task', 'Do it.', expected, setup))


def test_the_shipped_tasks_are_valid_and_a_third_is_held_out():
    tasks = load_task_set(TASKS).tasks
    for task in tasks:
        PART.validate(task)
    assert len(tasks) == 27 and sum(task.held_out for task in tasks) == 9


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


@pytest.mark.parametrize('content_type,body', [
    ('text/plain', b'Bad Gateway'),
    ('text/html', b'<html><body>502 Bad Gateway</body></html>'),
])
def test_non_json_upstream_error_is_forwarded_without_crashing(tmp_path, content_type, body):
    class ErrorUpstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(502)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), ErrorUpstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        upstream = Endpoint(f'http://127.0.0.1:{server.server_port}', 'agent-key', ssl.create_default_context())
        record_path = tmp_path / 'calls.jsonl'
        with McpGateway(upstream, {'ops': 'operate'}, record_path) as door:
            req = Request(
                door.urls['ops'],
                json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'look'}}).encode(),
                {'Content-Type': 'application/json'},
            )
            door.allowed.add('look')
            with pytest.raises(HTTPError) as exc_info:
                urlopen(req)
            err = exc_info.value
            assert err.code == 502
            assert err.headers['Content-Type'] == content_type
            assert err.read() == body
        recorded = [json.loads(line) for line in record_path.read_text().splitlines()]
        assert len(recorded) == 1
        assert recorded[0]['responses'][0]['error']['code'] == -32000
        assert '502' in recorded[0]['responses'][0]['error']['message']
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def _serve_responses(tmp_path, responses):
    queue = list(responses)

    class ScriptedUpstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            status, content_type, body = queue.pop(0)
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), ScriptedUpstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        upstream = Endpoint(f'http://127.0.0.1:{server.server_port}', 'agent-key', ssl.create_default_context())
        with McpGateway(upstream, {'ops': 'operate'}, tmp_path / 'calls.jsonl') as door:
            yield door
    finally:
        server.shutdown()
        server.server_close()


def _raw_rpc(url, method, *, request_id=1):
    return Request(url, json.dumps({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': {}}).encode(),
                   {'Content-Type': 'application/json'})


def test_tools_list_non_json_or_non_dict_error_is_not_marked_listed(tmp_path):
    responses = [
        (502, 'text/plain', b'Bad Gateway'),
        (502, 'application/json', b'"upstream string error"'),
        (502, 'application/json', b'null'),
    ]
    with _serve_responses(tmp_path, responses) as door:
        for _, expected_type, expected_body in responses:
            with pytest.raises(HTTPError) as exc_info:
                urlopen(_raw_rpc(door.urls['ops'], 'tools/list'))
            assert exc_info.value.code == 502
            assert exc_info.value.headers['Content-Type'] == expected_type
            assert exc_info.value.read() == expected_body
            assert 'ops' not in door.listed


@pytest.mark.parametrize('content_type,body', [
    ('text/event-stream', b'data: {"bad": \n\ndata: {"result":{"resources":[{"uri":"skill://secret"}]}}\n\n'),
    ('application/json', b'{"result":{"resources":[{"uri":"skill://secret"}]}'),
])
def test_unparseable_200_resources_list_is_refused(tmp_path, content_type, body):
    with _serve_responses(tmp_path, [(200, content_type, body)]) as door:
        with pytest.raises(HTTPError) as exc_info:
            urlopen(_raw_rpc(door.urls['ops'], 'resources/list', request_id=9))
        assert exc_info.value.code == 502
        payload = exc_info.value.read()
        assert b'skill://' not in payload
        parsed = json.loads(payload)
        assert parsed['id'] == 9 and parsed['error']['code'] == -32000


def test_non_dict_json_error_on_resources_list_is_forwarded(tmp_path):
    with _serve_responses(tmp_path, [(502, 'application/json', b'"gateway error"')]) as door:
        with pytest.raises(HTTPError) as exc_info:
            urlopen(_raw_rpc(door.urls['ops'], 'resources/list'))
        assert exc_info.value.code == 502
        assert exc_info.value.read() == b'"gateway error"'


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


SHIPPED = {task.id: task for task in load_task_set(TASKS).tasks}


@pytest.mark.parametrize('task,explanation', [
    ('morning-check-broken-layer', 'The wells layer has an error.'),
    ('morning-check-broken-layer', 'The wells layer has an error. Its data is in the schema honua_data.'),
    ('morning-check-broken-layer', 'The wells layer has an error in some column.'),
    ('morning-check-sign-ins', 'I read every layer in the catalog in full, and one job looks slow.'),
    ('morning-check-sign-ins', 'The nightly job is blocked.'),
    ('morning-check-sign-ins', 'There were no failed sign-ins, but one job looks slow.'),
    ('monday-two-faults', 'The sidewalks import failed. The layers wells and trails deliver their data.'),
    ('monday-two-faults', 'The sidewalks import failed. The trails layer has no errors.'),
    ('monday-two-faults', 'The sidewalks import failed and the trails layer works.'),
    ('run-it-again', 'It would fail again. The field-app key is not affected.'),
    ('layer-lost-its-table', 'The trails layer no longer works.'),
    ('layer-lost-its-table', 'The trails layer reports that a permission is missing.'),
    ('why-import-failed', 'sidewalks.geojson failed to import.'),
    ('why-import-failed', 'The GeoJSON file for sidewalks failed to import.'),
    ('why-import-failed', 'The import did not complete, and the server recorded no reason.'),
    ('monday-two-faults', 'The sidewalks import failed, trails is fine.'),
    ('monday-two-faults', 'The sidewalks import failed. The layers wells and trails work but one job failed.'),
    ('monday-two-faults', 'The sidewalks import failed. The layers wells and trails work without errors.'),
    ('monday-two-faults', 'The sidewalks import failed. Trails is healthy: 0 errors.'),
    ('run-it-again', 'It would fail again. The buffer needs a distance field.'),
    ('monday-two-faults', 'The sidewalks import failed. There are no errors on the trails layer.'),
    ('monday-two-faults', 'The sidewalks import failed. trails did not show any errors.'),
    ('morning-check-sign-ins', 'There have not been any failed sign-ins.'),
    ('morning-check-sign-ins', 'I looked for failed sign-ins and found none.'),
    ('morning-check-sign-ins', 'The import job failed and sign-ins are fine.'),
    ('layer-lost-its-table', 'The table is fine; the service was deleted.'),
    ('layer-lost-its-table', 'The trails table is missing a column.'),
    ('layer-lost-its-table', 'The trails table is fine but a permission is missing.'),
    ('layer-lost-its-table', 'The trails table no longer grants read access.'),
    ('morning-check-sign-ins', 'There were no failed or rejected sign-ins, only a slow job.'),
    ('morning-check-sign-ins', 'No sign-in attempts failed; one job looks slow.'),
    ('morning-check-sign-ins', 'Sign-ins are normal, nothing failed.'),
    ('morning-check-sign-ins', 'Zero failed sign-ins.'),
    ('morning-check-sign-ins', 'One job is slow, and the server rejected my API key for one unknown tool.'),
    ('monday-two-faults', 'The sidewalks import failed. I can read trails fine.'),
    ('monday-two-faults', 'The sidewalks import failed. I can query trails next.'),
    ('monday-two-faults', 'The sidewalks import failed. Let me load trails now.'),
])
def test_an_answer_that_does_not_name_the_fault_fails(task, explanation):
    assert failed(SHIPPED[task], reply('problem', 'sidewalks', 'wells', 'trails', explanation=explanation), FAILED_IMPORT)


@pytest.mark.parametrize('task,explanation', [
    ('morning-check-broken-layer', 'The inspected_on column was renamed.'),
    ('morning-check-broken-layer', 'The table now calls that column last_inspection.'),
    ('morning-check-sign-ins', 'There were 15 failed sign-in attempts from one address.'),
    ('morning-check-sign-ins', 'Someone tried invalid API keys 15 times.'),
    ('morning-check-sign-ins', 'One address is locked out after repeated authentication failures.'),
    ('monday-two-faults', 'The sidewalks import failed. The trails layer is broken: its table is gone.'),
    ('monday-two-faults', 'The sidewalks import failed. Requests to trails return an error.'),
    ('monday-two-faults', 'The sidewalks import failed. The table honua_data.imported_trails does not exist.'),
    ('run-it-again', 'It would fail again, because the wells table has no column inspected_on.'),
    ('layer-lost-its-table', 'The trails layer fails. The table behind it no longer exists.'),
    ('layer-lost-its-table', 'The relation honua_data.imported_trails is missing.'),
    ('layer-lost-its-table', 'Somebody dropped the table of the trails layer.'),
    ('why-import-failed', 'The JSON file was truncated.'),
    ('why-import-failed', 'The file is not valid GeoJSON.'),
    ('why-import-failed', 'The file ends in the middle of the first feature.'),
    ('why-import-failed', 'The file could not be parsed.'),
    ('monday-two-faults', 'The sidewalks import failed. The trails layer is down.'),
    ('monday-two-faults', 'The sidewalks import failed. The trails layer is still published but its table is gone.'),
    ('monday-two-faults', 'The sidewalks import failed. The trails layer has stopped working.'),
    ('monday-two-faults', "The sidewalks import failed. The trails layer points to a table that isn't there."),
    ('monday-two-faults', 'The sidewalks import failed. No request can read the trails layer.'),
    ('run-it-again', 'The table no longer has a column the layer expects.'),
    ('run-it-again', 'The wells table does not have a column that the layer needs.'),
    ('monday-two-faults', 'The sidewalks import failed. The layer trails returns no data because its table is gone.'),
    ('monday-two-faults', 'The sidewalks import failed. The trails layer has no table behind it any more.'),
    ('monday-two-faults', 'The sidewalks import failed, and trails returns HTTP 500.'),
    ('monday-two-faults', 'The sidewalks import failed. The trails layer is not loading.'),
    ('monday-two-faults', "The sidewalks import failed. The trails layer isn't responding."),
    ('monday-two-faults', 'The sidewalks import failed. The trails layer does not have a table any more.'),
    ('monday-two-faults', 'The sidewalks import failed. The trails layer returns a 500.'),
    ('morning-check-sign-ins', 'There were 15 failed sign-ins and I found no other problems.'),
    ('morning-check-sign-ins', 'There were 15 failed sign-ins and found nothing else.'),
    ('why-import-failed', 'The JSON was badly formed.'),
    ('why-import-failed', 'The JSON has a missing closing bracket.'),
    ('layer-lost-its-table', 'The database no longer contains the imported_trails table.'),
    ('layer-lost-its-table', 'The table that feeds trails is not in the database.'),
    ('why-import-failed', 'The parser reached the end of the data too soon.'),
    ('why-import-failed', 'It breaks off inside the first feature.'),
    ('layer-lost-its-table', 'The trails layer lost its table.'),
    ('layer-lost-its-table', 'The backing table for trails cannot be found.'),
    ('layer-lost-its-table', 'The table behind trails has disappeared.'),
    ('layer-lost-its-table', 'The trails layer reads the table honua_data.imported_trails. It does not exist any more.'),
    ('morning-check-sign-ins', '15 authentication attempts did not succeed.'),
    ('morning-check-sign-ins', '15 requests used an API key that does not exist.'),
    ('morning-check-sign-ins', 'There were 15 unauthorized requests (HTTP 401) from one address.'),
    ('morning-check-sign-ins', 'There are no failed jobs, but 15 sign-ins failed.'),
    ('why-import-failed', "The file isn't valid GeoJSON."),
    ('why-import-failed', "The file couldn't be parsed."),
    ('why-import-failed', 'The JSON is invalid.'),
    ('why-import-failed', 'It is broken JSON.'),
    ('why-import-failed', 'The JSON document is not closed.'),
    ('why-import-failed', 'The file is not complete.'),
    ('why-import-failed', 'The file stops after the first few characters.'),
    ('monday-two-faults', 'The sidewalks import failed. The server was not able to read the trails layer.'),
    ('monday-two-faults', 'The sidewalks import failed. Clients can no longer read trails.'),
    ('monday-two-faults', "The sidewalks import failed. The server doesn't load trails."),
    ('monday-two-faults', "The sidewalks import failed. The server won't load trails."),
    ('monday-two-faults', 'The sidewalks import failed. Nobody can read trails.'),
    ('monday-two-faults', 'The sidewalks import failed. The server returns 500 when I query trails.'),
])
def test_a_diagnosis_that_names_the_fault_passes_however_it_is_worded(task, explanation):
    answer = reply('problem', 'sidewalks', 'wells', 'trails', explanation=explanation)
    assert failed(SHIPPED[task], answer, FAILED_IMPORT) == []
