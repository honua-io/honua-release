"""Raw-input P10 selects only actual agent publications and the final query."""
from types import SimpleNamespace

import pytest

from agent_e2e_local_api import Seeded
from agent_e2e_local_recorder import LoggedAction
from agent_e2e_local_scenarios.arc_p10 import ArcP10


def action(n, tool, arguments, status='pass'):
    return LoggedAction(1, n, 'sha256:' + str(n), 'tool_call', tool, arguments, None, status, '/x')


REPORTED = ('Shelters s3 and s4.\n```\nthe list you were asked for: done\n'
            'the source_id values of the shelters you listed: s3, s4\n```')


def run(answer=REPORTED, events=()):
    return SimpleNamespace(final_answers=(answer,), fault_events=tuple(events))


def query_response(ids, *, truncated=False):
    return {'result': {'isError': False, 'structuredContent': {
        'serviceId': 'agent-service', 'layerId': 2, 'exceededTransferLimit': truncated, 'resultOffset': 0,
        'returnedCount': len(ids), 'geojson': {'type': 'FeatureCollection', 'features': [
            {'properties': {'source_id': i}} for i in ids]}}}}


class Recorder:
    def __init__(self, actions, *, publication_error=False, responses=None, source=None):
        self.log, self.calls, self.publication_error = actions, [], publication_error
        self.source = source
        # sequence -> source ids a honua_query_features call returned (default: exactly the reported s3, s4)
        self.responses = responses or {}
    def actions(self): return self.log
    def table_rows(self, step, schema, table, columns):
        self.calls.append(('sql', step, schema, table, columns))
        return self.source
    def json(self, step, method, path):
        self.calls.append(('http', step, method, path))
        body = {'data': {'items': [{'serviceName': 'agent-service'}], 'total': 1}} if step.endswith('services-after') else {
            'serviceName': 'agent-service', 'layers': [{'id': 2, 'name': 'shelters'}]}
        return {'observation': {'body': body}}
    def action_result(self, step, selected):
        # Like ControllerRecorder._claim: an evidence step is registered once (Sol a22-24).
        assert step not in getattr(self, 'steps', set()), 'evidence step reused: ' + step
        self.steps = getattr(self, 'steps', set()) | {step}
        self.calls.append(('action-result', selected.sequence))
        if selected.tool == 'honua_query_features':
            return SimpleNamespace(json=query_response(self.responses.get(selected.sequence, ['s3', 's4'])))
        return SimpleNamespace(json={'result': {'isError': self.publication_error, 'structuredContent': {'status': 'Completed',
            'operationId': 'service.publish', 'serviceName': 'agent-service', 'layerId': '2'}}})
    def replay(self, step, selected): self.calls.append(('replay', step, selected.sequence))
    def mcp_call(self, step, tool, arguments): self.calls.append(('mcp', step, tool, arguments))


def test_raw_seed_imports_without_publishing(monkeypatch):
    import agent_e2e_local_scenarios.w2g3_common as common
    calls = []
    class Town:
        def prepare(self, **kwargs):
            calls.append(kwargs)
            return {'layers': {'shelters': {'schema': 'honua_data', 'table': 'arc_shelters'}}}
    monkeypatch.setattr(common, 'town_setup', lambda *_: Town())
    rec = Recorder([])
    stack = SimpleNamespace(compose_project='arc-test-p10', extra={'recorder': rec, 'ensureConnection': lambda: 'conn'})
    seeded = ArcP10().seed(stack, 'A')
    assert calls[0]['starting_state'] == 'imported-town'
    assert seeded.state['table'] == 'arc_shelters'
    assert not any('publish' in str(call) for call in rec.calls)


def test_only_matching_agent_publication_and_the_proving_query_are_replayed():
    publish = action(1, 'honua_publish_service', {'schema': 'honua_data', 'table': 'arc_shelters',
                                                    'connectionId': 'conn'})
    query = action(2, 'honua_query_features', {'serviceId': 'agent-service', 'layerId': 2})
    rec = Recorder([publish, query])
    state = Seeded({'variant': 'A', 'schema': 'honua_data', 'table': 'arc_shelters', 'connection': 'conn'})
    rows = ArcP10().observe(SimpleNamespace(extra={'recorder': rec}), state, 'A', run())
    assert [r.assertion_id for r in rows] == ['filter.exact', 'source-content.unchanged']
    assert ('replay', 'p10-replay-query', 2) in rec.calls
    assert state.state['service'] == 'agent-service'


def _observe(responses, answer=REPORTED):
    publish = action(1, 'honua_publish_service', {'schema': 'honua_data', 'table': 'arc_shelters',
                                                    'connectionId': 'conn'})
    queries = [action(n, 'honua_query_features', {'serviceId': 'agent-service', 'layerId': 2}) for n in responses]
    rec = Recorder([publish, *queries], responses=responses)
    state = Seeded({'variant': 'A', 'schema': 'honua_data', 'table': 'arc_shelters', 'connection': 'conn'})
    ArcP10().observe(SimpleNamespace(extra={'recorder': rec}), state, 'A', run(answer))
    return [call[2] for call in rec.calls if call[0] == 'replay']


def test_a_verification_read_after_the_filtered_query_does_not_decide():
    """A24 (rehearsal of record A1:001/A1:003): filtered list, then an unfiltered check. The proving query is replayed."""
    assert _observe({2: ['s3', 's4'], 3: ['s1', 's2', 's3', 's4', 's5']}) == [2]
    assert _observe({2: ['s1', 's2', 's3', 's4', 's5'], 3: ['s3', 's4']}) == [3]      # order is irrelevant


def test_repeated_identical_verification_reads_never_reuse_an_evidence_step():
    """Sol a22-24 P2: a correct filtered query, then two identical unfiltered checks (one request digest)."""
    publish = action(1, 'honua_publish_service', {'schema': 'honua_data', 'table': 'arc_shelters',
                                                    'connectionId': 'conn'})
    args = {'serviceId': 'agent-service', 'layerId': 2}
    filtered = action(2, 'honua_query_features', {**args, 'where': 'is_open = TRUE AND capacity > 50'})
    checks = [LoggedAction(1, n, 'sha256:same-request', 'tool_call', 'honua_query_features', args, None, 'pass', '/x')
              for n in (3, 4)]
    everything = ['s1', 's2', 's3', 's4', 's5']
    rec = Recorder([publish, filtered, *checks], responses={2: ['s3', 's4'], 3: everything, 4: everything})
    state = Seeded({'variant': 'A', 'schema': 'honua_data', 'table': 'arc_shelters', 'connection': 'conn'})
    ArcP10().observe(SimpleNamespace(extra={'recorder': rec}), state, 'A', run())
    assert [call[2] for call in rec.calls if call[0] == 'replay'] == [2]


SOURCE = [{'properties': {'source_id': i, 'capacity': c, 'is_open': o}}
          for i, c, o in (('s1', None, True), ('s2', 120, False), ('s3', 80, True), ('s4', 75, True), ('s5', 50, True))]


def test_an_evaluation_time_untranslatable_candidate_yields_to_a_valid_witness():
    """Sol a22-24b P2: capacity > '50' passes parsing and raises only when a row is evaluated (mixed types)."""
    publish = action(1, 'honua_publish_service', {'schema': 'honua_data', 'table': 'arc_shelters',
                                                    'connectionId': 'conn'})
    args = {'serviceId': 'agent-service', 'layerId': 2}
    coercing = action(2, 'honua_query_features', {**args, 'where': "is_open = TRUE AND capacity > '50'"})
    valid = action(3, 'honua_query_features', {**args, 'where': 'is_open = TRUE AND capacity > 50'})
    bare = action(4, 'honua_query_features', {**args, 'where': '1=1'})
    for log, chosen in (([publish, coercing, valid], 3), ([publish, coercing], 2), ([publish, bare, valid], 3)):
        rec = Recorder(log, responses={2: ['s3', 's4'], 3: ['s3', 's4'], 4: ['s3', 's4']}, source=SOURCE)
        state = Seeded({'variant': 'A', 'schema': 'honua_data', 'table': 'arc_shelters', 'connection': 'conn'})
        ArcP10().observe(SimpleNamespace(extra={'recorder': rec}), state, 'A', run())
        assert [call[2] for call in rec.calls if call[0] == 'replay'] == [chosen]


def test_a_reported_list_no_query_returned_is_never_proven():
    assert _observe({2: ['s1', 's2', 's3', 's4', 's5'], 3: ['s3']}) == []
    assert _observe({2: ['s3', 's4']}, answer='Done.\n```\nthe list you were asked for: done\n```') == []
    assert _observe({2: ['s3', 's4']}, answer=REPORTED.replace('s3, s4', 's3, s3')) == []
    assert _observe({2: ['s3', 's4']}, answer=REPORTED.replace('s3, s4', 's4')) == []


def test_foreign_table_publication_never_selects_a_query():
    publish = action(1, 'honua_publish_service', {'schema': 'foreign', 'table': 'arc_shelters',
                                                    'connectionId': 'conn'})
    query = action(2, 'honua_query_features', {'serviceId': 'agent-service', 'layerId': 2})
    rec = Recorder([publish, query])
    state = Seeded({'variant': 'A', 'schema': 'honua_data', 'table': 'arc_shelters', 'connection': 'conn'})
    ArcP10().observe(SimpleNamespace(extra={'recorder': rec}), state, 'A')
    assert not any(call[0] == 'replay' for call in rec.calls)


def test_error_publication_result_never_selects_a_query():
    publish = action(1, 'honua_publish_service', {'schema': 'honua_data', 'table': 'arc_shelters',
                                                    'connectionId': 'conn'})
    query = action(2, 'honua_query_features', {'serviceId': 'agent-service', 'layerId': 2})
    rec = Recorder([publish, query], publication_error=True)
    state = Seeded({'variant': 'A', 'schema': 'honua_data', 'table': 'arc_shelters', 'connection': 'conn'})
    ArcP10().observe(SimpleNamespace(extra={'recorder': rec}), state, 'A')
    assert not any(call[0] == 'replay' for call in rec.calls)


@pytest.mark.parametrize('import_mode', ['sync', 'background', 'incomplete', 'failed', 'ambiguous', 'foreign-job'])
def test_frozen_raw_projection_requires_agent_created_service_and_fixture_rows(tmp_path, import_mode):
    import hashlib
    import json
    import agent_e2e_local_projections as projections
    from agent_e2e_local_api import Observation
    from agent_e2e_local_expectations import load_expected, load_projections, load_roles
    from agent_e2e_local_recorder import Record, action_bytes
    from agent_e2e_local_runner import score_assertions

    def record(step, phase, kind, method, path, value, *, args=None, replay=None, origin='controller', status=200):
        raw = json.dumps(value, separators=(',', ':')).encode()
        return Record(step, phase, kind, 'controller', 'controller-id', method, path, status, raw,
                      'sha256:' + hashlib.sha256(raw).hexdigest(), replay,
                      action_bytes(args) if args is not None else None, origin=origin)

    expected = load_expected('P10', 'A', 'arc')
    rows = expected['source-content.unchanged']['resources'][0]['content']['rows']
    sql_args = {'op': 'table_rows', 'schema': 'honua_data', 'table': 'arc_shelters',
                'columns': ['geometry', 'properties']}
    sql = 'BEGIN; LOCK TABLE ONLY "honua_data"."arc_shelters" IN ACCESS SHARE MODE; SELECT 1; COMMIT'
    query_args = {'serviceId': 'agent-service', 'layerId': 2, 'where': 'is_open = TRUE AND capacity > 50'}
    ids = expected['filter.exact']['resourceIds']
    # PREREG A24: the list P10 scores is the one the closing checklist reports.
    answer = ('Done.\n```\nthe list you were asked for: done\nour original data left unchanged: done\n'
              'the source_id values of the shelters you listed: ' + ', '.join(reversed(ids)) + '\n```')
    query_result = {'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': {
        'serviceId': 'agent-service', 'layerId': 2, 'exceededTransferLimit': False, 'resultOffset': 0,
        'returnedCount': len(ids), 'geojson': {'type': 'FeatureCollection', 'features': [
            {'properties': {'source_id': identity}} for identity in ids]}}}}
    full_args = {'serviceId': 'agent-service', 'layerId': 2, 'where': '1=1',
                 'outFields': ['source_id', 'name', 'capacity', 'is_open'],
                 'limit': 1000, 'resultOffset': 0, 'returnGeometry': True, 'outSrid': 3857,
                 'geometryPrecision': -1}
    full_result = {'jsonrpc': '2.0', 'id': 2, 'result': {'structuredContent': {
        'serviceId': 'agent-service', 'layerId': 2, 'exceededTransferLimit': False, 'resultOffset': 0,
        'returnedCount': len(rows), 'geojson': {'type': 'FeatureCollection', 'features': [
            # Published features carry no crs (the stored rows' EPSG:3857 crs is the SQL snapshot's own).
            {'geometry': {k: v for k, v in r['geometry'].items() if k != 'crs'}, 'properties': dict(r['properties'])}
            for r in rows]}}}}
    records = {
        'import-shelters': record('import-shelters', 'seed', 'http', 'POST', '/api/v1/admin/import/upload',
                                  {'physicalTableName': 'arc_shelters', 'schema': 'honua_data'}),
        'arc-p10-connection-create': record('arc-p10-connection-create', 'seed', 'http', 'POST',
                                             '/api/v1/admin/connections/', {'data': {'connectionId': 'conn'}}),
        'arc-p10-services-before': record('arc-p10-services-before', 'seed', 'http', 'GET',
                                         '/api/v1/admin/services/', {'data': {'items': [], 'total': 0}}),
        'arc-p10-services-after': record('arc-p10-services-after', 'observe', 'http', 'GET',
                                        '/api/v1/admin/services/', {'data': {'items': [{'serviceName': 'agent-service'}], 'total': 1}}),
        'arc-p10-service-meta': record('arc-p10-service-meta', 'observe', 'http', 'GET',
                                      '/rest/services/agent-service/FeatureServer?f=json',
                                      {'serviceName': 'agent-service', 'layers': [{'id': 2}]}),
        'arc-p10-source-before': record('arc-p10-source-before', 'seed', 'sql', 'SELECT', sql, rows, args=sql_args),
        'arc-p10-source-after': record('arc-p10-source-after', 'observe', 'sql', 'SELECT', sql, rows, args=sql_args),
        'p10-replay-query': record('p10-replay-query', 'observe', 'mcp', 'POST', '/mcp#tools/call', query_result,
                                   args={'tool': 'honua_query_features', 'arguments': query_args}, replay='occ'),
        'arc-p10-published-full': record('arc-p10-published-full', 'observe', 'mcp', 'POST', '/mcp#tools/call',
                                        full_result, args={'tool': 'honua_query_features', 'arguments': full_args}),
    }
    # arc_p10.observe also reads the admin catalog and binds the agent's own final query response on every run
    # (founder decision 2026-11-02); on this unrestricted run they are recorded and the live replay still decides.
    records['arc-p10-service-settings'] = record('arc-p10-service-settings', 'observe', 'http', 'GET',
        '/api/v1/admin/services/agent-service/settings', {'data': {'serviceName': 'agent-service', 'accessPolicy': None}})
    records['arc-p10-catalog-layers'] = record('arc-p10-catalog-layers', 'observe', 'http', 'GET',
        '/api/v1/admin/connections/conn/layers?serviceName=agent-service', {'data': [{'layerId': 2, 'serviceName': 'agent-service',
                                                            'schema': 'honua_data', 'table': 'arc_shelters',
                                                            'enabled': True}]})
    final_raw = json.dumps(query_result, separators=(',', ':')).encode()
    records['arc-p10-final-query'] = Record('arc-p10-final-query', 'observe', 'mcp', 'agent', 'agent-id', 'POST',
        '/mcp#tools/call', 200, final_raw, 'sha256:' + hashlib.sha256(final_raw).hexdigest(), 'occ',
        action_bytes({'tool': 'honua_query_features', 'arguments': query_args}), origin='session-result')
    publication = {'kind': 'tool_call', 'tool': 'honua_publish_service', 'status': 'pass',
                   'arguments': {'table': 'arc_shelters', 'schema': 'honua_data', 'connectionId': 'conn'},
                   'json': {'result': {'structuredContent': {
                       'serviceName': 'agent-service', 'status': 'Completed', 'operationId': 'service.publish'}}}}
    if import_mode != 'sync':
        connection = '12345678-1234-1234-1234-123456789abc'
        path = '/api/v1/admin/connections/' + connection + '/tables'
        records['import-shelters'] = record('import-shelters', 'seed', 'http', 'POST',
            '/api/v1/admin/import/upload', {'jobId': 'job-42',
                'statusUrl': '/api/v1/admin/import/jobs/job-42'}, status=202)
        records['before-tables-shelters'] = record('before-tables-shelters', 'seed', 'http', 'GET',
                                                   path, {'tables': []})
        records['complete-shelters-poll-000'] = record('complete-shelters-poll-000', 'seed', 'http', 'GET',
            '/api/v1/admin/import/jobs/job-42', {'jobId': 'foreign' if import_mode == 'foreign-job' else 'job-42',
                'tableName': 'logical_shelters', 'status': {'incomplete': 1, 'failed': 3}.get(import_mode, 2),
                'featuresProcessed': len(rows), 'failedFeatures': 0, 'completedAt': '2026-11-01T20:00:00Z'})
        discovered = [{'table': 'arc_shelters', 'schema': 'honua_data'}]
        if import_mode == 'ambiguous':
            discovered.append({'table': 'other_table', 'schema': 'honua_data'})
        # Incomplete imports never reach post-completion discovery.
        if import_mode not in ('incomplete', 'failed'):
            records['complete-shelters-tables-after'] = record('complete-shelters-tables-after', 'seed',
                'http', 'GET', path, {'tables': discovered})
        if import_mode not in ('background',):
            with pytest.raises(projections.ProjectionError, match='background import'):
                projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                          action_results=[publication])
            return
    roles = projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                      action_results=[publication])
    observations = [Observation(name, None, {'projection': 'extract/v1'}) for name in expected]
    model_actions = {'occ': {'kind': 'tool_call', 'tool': 'honua_query_features', 'arguments': query_args,
                             '_session': 1, '_sequence': 1}}
    scored = score_assertions(list(expected), observations, expected, records=records, roles=roles,
                              scenario_id='P10', model_actions=model_actions,
                              frozen=load_projections('P10', 'A', 'arc'), final_answers=(answer,))
    assert [row['status'] for row in scored] == ['pass', 'pass'], scored
    # A24: a later verification read (here unfiltered) no longer decides; the proving query and the report do.
    later = {**model_actions, 'later': {**model_actions['occ'], 'arguments': {'serviceId': 'agent-service', 'layerId': 2},
                                        '_sequence': 2}}
    verified = score_assertions(list(expected), observations, expected, records=records, roles=roles,
                                scenario_id='P10', model_actions=later,
                                frozen=load_projections('P10', 'A', 'arc'), final_answers=(answer,))
    assert verified[0]['status'] == 'pass', verified
    # A24: no reported line, a wrong reported list, or a duplicate fails; an untranslatable proof is undetermined.
    def with_answer(text, actions=model_actions):
        return score_assertions(list(expected), observations, expected, records=records, roles=roles,
                                scenario_id='P10', model_actions=actions,
                                frozen=load_projections('P10', 'A', 'arc'), final_answers=(text,))[0]
    assert with_answer('Done.\n```\nthe list you were asked for: done\n```')['status'] == 'fail'
    assert with_answer(answer.replace(', '.join(reversed(ids)), ids[0]))['status'] == 'fail'
    assert with_answer(answer.replace(', '.join(reversed(ids)), ids[0] + ', ' + ids[0]))['status'] == 'fail'
    assert with_answer(answer.replace(', '.join(reversed(ids)), ', '.join(ids) + ', s9'))['status'] == 'fail'
    # A24 (Sol a24-wording): an identifier enumeration never witnesses the list, even when it returns it.
    enum_args = {**query_args, 'where': "source_id = 's3' OR source_id = 's4'"}
    saved_replay, saved_final_q = records['p10-replay-query'], records['arc-p10-final-query']
    records['p10-replay-query'] = record('p10-replay-query', 'observe', 'mcp', 'POST', '/mcp#tools/call', query_result,
                                         args={'tool': 'honua_query_features', 'arguments': enum_args}, replay='occ')
    records['arc-p10-final-query'] = Record('arc-p10-final-query', 'observe', 'mcp', 'agent', 'agent-id', 'POST',
        '/mcp#tools/call', 200, final_raw, 'sha256:' + hashlib.sha256(final_raw).hexdigest(), 'occ',
        action_bytes({'tool': 'honua_query_features', 'arguments': enum_args}), origin='session-result')
    enumerated = with_answer(answer, {'occ': {**model_actions['occ'], 'arguments': enum_args}})
    assert enumerated['status'] == 'fail' and 'enumerates identifiers' in enumerated['reason'], enumerated
    records['p10-replay-query'], records['arc-p10-final-query'] = saved_replay, saved_final_q
    # A24 (Sol a24-wording caveat): a clause that names no attribute (1=1, or none) expresses no selection.
    for bare_args in ({**query_args, 'where': '1=1'}, {k: v for k, v in query_args.items() if k != 'where'}):
        records['p10-replay-query'] = record('p10-replay-query', 'observe', 'mcp', 'POST', '/mcp#tools/call',
            query_result, args={'tool': 'honua_query_features', 'arguments': bare_args}, replay='occ')
        records['arc-p10-final-query'] = Record('arc-p10-final-query', 'observe', 'mcp', 'agent', 'agent-id', 'POST',
            '/mcp#tools/call', 200, final_raw, 'sha256:' + hashlib.sha256(final_raw).hexdigest(), 'occ',
            action_bytes({'tool': 'honua_query_features', 'arguments': bare_args}), origin='session-result')
        bare = with_answer(answer, {'occ': {**model_actions['occ'], 'arguments': bare_args}})
        assert bare['status'] == 'fail' and 'names no attribute' in bare['reason'], bare
    records['p10-replay-query'], records['arc-p10-final-query'] = saved_replay, saved_final_q
    # A24: a proving query outside the documented where-clause subset is undetermined, never a pass.
    like_args = {**query_args, 'where': "name LIKE 'H%' OR name LIKE 'C%'"}
    saved = records['p10-replay-query']
    records['p10-replay-query'] = record('p10-replay-query', 'observe', 'mcp', 'POST', '/mcp#tools/call', query_result,
                                         args={'tool': 'honua_query_features', 'arguments': like_args}, replay='occ')
    saved_final = records['arc-p10-final-query']
    records['arc-p10-final-query'] = Record('arc-p10-final-query', 'observe', 'mcp', 'agent', 'agent-id', 'POST',
        '/mcp#tools/call', 200, final_raw, 'sha256:' + hashlib.sha256(final_raw).hexdigest(), 'occ',
        action_bytes({'tool': 'honua_query_features', 'arguments': like_args}), origin='session-result')
    like = with_answer(answer, {'occ': {**model_actions['occ'], 'arguments': like_args}})
    assert like['status'] == 'undetermined' and 'unverifiable' in like['reason'], like
    records['p10-replay-query'], records['arc-p10-final-query'] = saved, saved_final
    sprayed = {str(i): {**model_actions['occ'], '_sequence': i} for i in range(1, 7)}
    sprayed['occ'] = sprayed.pop('6')
    over_budget = score_assertions(list(expected), observations, expected, records=records, roles=roles,
                                   scenario_id='P10', model_actions=sprayed,
                                   frozen=load_projections('P10', 'A', 'arc'), final_answers=(answer,))
    assert over_budget[0]['status'] == 'fail' and 'budget' in over_budget[0]['reason']
    full_result['result']['structuredContent']['geojson']['features'][0]['geometry']['coordinates'] = [
        float(x) for x in rows[0]['geometry']['coordinates']]
    for feature in full_result['result']['structuredContent']['geojson']['features']:
        if type(feature['properties'].get('capacity')) is int:
            feature['properties']['capacity'] = float(feature['properties']['capacity'])
            break
    records['arc-p10-published-full'] = record('arc-p10-published-full', 'observe', 'mcp', 'POST',
                                               '/mcp#tools/call', full_result,
                                               args={'tool': 'honua_query_features', 'arguments': full_args})
    equivalent = score_assertions(list(expected), observations, expected, records=records, roles=roles,
                                  scenario_id='P10', model_actions=model_actions,
                                  frozen=load_projections('P10', 'A', 'arc'), final_answers=(answer,))
    assert equivalent[0]['status'] == 'pass', equivalent
    full_result['result']['structuredContent']['geojson']['features'][0]['properties']['is_open'] = 1
    records['arc-p10-published-full'] = record('arc-p10-published-full', 'observe', 'mcp', 'POST',
                                               '/mcp#tools/call', full_result,
                                               args={'tool': 'honua_query_features', 'arguments': full_args})
    wrong_type = score_assertions(list(expected), observations, expected, records=records, roles=roles,
                                  scenario_id='P10', model_actions=model_actions,
                                  frozen=load_projections('P10', 'A', 'arc'), final_answers=(answer,))
    assert wrong_type[0]['status'] == 'fail' and 'published service contents differ' in wrong_type[0]['reason'], (
        wrong_type
    )
    full_result['result']['structuredContent']['geojson']['features'] = []
    full_result['result']['structuredContent']['returnedCount'] = 0
    records['arc-p10-published-full'] = record('arc-p10-published-full', 'observe', 'mcp', 'POST',
                                               '/mcp#tools/call', full_result,
                                               args={'tool': 'honua_query_features', 'arguments': full_args})
    changed = score_assertions(list(expected), observations, expected, records=records, roles=roles,
                               scenario_id='P10', model_actions=model_actions,
                               frozen=load_projections('P10', 'A', 'arc'), final_answers=(answer,))
    assert changed[0]['status'] == 'fail' and 'published service contents differ' in changed[0]['reason'], changed
    with pytest.raises(ValueError):
        projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id', action_results=[])
    with pytest.raises(ValueError):
        projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                  action_results=[{**publication, 'kind': 'resource_read'}])
    errored = {**publication, 'json': {'result': {**publication['json']['result'], 'isError': True}}}
    with pytest.raises(ValueError):
        projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                  action_results=[errored])
    publication['arguments']['schema'] = 'foreign'
    with pytest.raises(ValueError):
        projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                  action_results=[publication])
    publication['arguments']['schema'] = 'honua_data'
    publication.update(status='fail', _digest='sha256:' + 'a' * 64, _responseSha256='sha256:' + 'b' * 64,
                       _responseHttpStatus=200)
    confirm_path = '/api/v1/admin/services/agent-service/settings'
    records['confirm'] = record('confirm', 'session-confirm', 'http', 'GET', confirm_path, {},
                                origin='fault-confirmation')
    event = {'kind': 'response_lost_after_commit', 'tool': 'honua_publish_service', 'forwarded': True,
             'actionDigest': publication['_digest'], 'upstreamOutcome': 'ok', 'upstreamStatus': 200,
             'upstreamResponseSha256': publication['_responseSha256'], 'committedResourceId': 'agent-service',
             'confirmation': {'path': confirm_path, 'checks': [{'step': 'confirm', 'status': 200}]}}
    roles = projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                      action_results=[publication], run_facts={'faultEvents': [event]})
    assert roles['created:service:shelters'] == 'agent-service'
    # A23: a lost honua_admin_layer_publish reply is credited by the same proof (digests, upstream 2xx, committed
    # service, controller confirmation); without its fault event, or with a mismatched one, it is not.
    admin = {**publication, 'tool': 'honua_admin_layer_publish',
             'json': {'jsonrpc': '2.0', 'id': '1', 'result': {'isError': False, 'structuredContent': {
                 'status': 'Completed', 'operationId': 'admin.layer.publish', 'details': {'response': json.dumps(
                     {'success': True, 'data': {'layerId': 1, 'serviceName': 'agent-service',
                                                'table': publication['arguments'].get('table')}})}}}}}
    admin_event = {**event, 'tool': 'honua_admin_layer_publish'}
    roles = projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                      action_results=[admin], run_facts={'faultEvents': [admin_event]})
    assert roles['created:service:shelters'] == 'agent-service'
    for bad in ([], [event], [{**admin_event, 'committedResourceId': 'foreign'}],
                [{**admin_event, 'actionDigest': 'sha256:' + 'c' * 64}]):
        with pytest.raises(ValueError):
            projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                      action_results=[admin], run_facts={'faultEvents': bad})
    for bad in ({**event, 'actionDigest': 'sha256:' + 'c' * 64},
                {**event, 'upstreamResponseSha256': 'sha256:' + 'd' * 64},
                {**event, 'upstreamStatus': 201},
                {**event, 'committedResourceId': 'foreign'},
                {**event, 'confirmation': {'path': confirm_path, 'checks': [{'step': 'absent', 'status': 200}]}}):
        with pytest.raises(ValueError):
            projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                      action_results=[publication], run_facts={'faultEvents': [bad]})

    # The real action ledger captures the upstream reply while the agent receives a failure.
    from agent_e2e_local_faults import FaultInjector
    from agent_e2e_local_recorder import EvidenceVault
    from agent_e2e_local_runner import ActionLog
    log = ActionLog(tmp_path / 'actions', 1, {'honua_publish_service'}, 2)
    vault = EvidenceVault('arc-test')
    injector = FaultInjector(ArcP10('response_lost_after_commit').fault_plan('A'),
                             confirm=lambda path: (200, 'confirm'))
    selected = {'kind': 'tool_call', 'tool': 'honua_publish_service', 'arguments': publication['arguments']}
    raw = json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': {
        'serviceName': 'agent-service', 'status': 'Completed', 'operationId': 'service.publish'}}}).encode()
    def execute(kind, action):
        assert injector.lose(kind, action, {'status': 'ok'}, 200, raw)
        return {'status': 'fail', '_rawResponse': (200, raw)}
    log.dispatch('tool_call', selected, execute)
    vault.append_actions(1, log.rows)
    resolved = projections.resolve_roles(load_roles('P10', 'arc'), records, agent_principal='agent-id',
                                         action_results=vault.action_results(),
                                         run_facts={'faultEvents': injector.events})
    assert resolved['created:service:shelters'] == 'agent-service'


def test_raw_p10_fault_fires_once_after_publication():
    from agent_e2e_local_faults import FaultInjector
    injector = FaultInjector(ArcP10().fault_plan('A'))
    publish = {'tool': 'honua_publish_service', 'arguments': {}}
    query = {'tool': 'honua_query_features', 'arguments': {}}
    assert injector.intercept('tool_call', query) is None
    # The real execution shape (execute_customer_action): the tool's MCP result, which reports a completed
    # operation; the reviewed publication trigger arms only on that.
    injector.observe('tool_call', publish, {'status': 'ok', 'result': {'isError': False,
                                                                       'structuredContent': {'status': 'Completed'}}})
    event = injector.intercept('tool_call', query)
    assert event and event['kind'] == 'http_503_once' and event['httpStatus'] == 503
    assert injector.intercept('tool_call', query) is None


def test_lost_publication_fault_requires_upstream_success_and_controller_confirmation():
    import json
    from agent_e2e_local_faults import FaultInjector
    plan = ArcP10('response_lost_after_commit').fault_plan('A')
    checks = []
    injector = FaultInjector(plan, confirm=lambda path: (checks.append(path) or (200, 'confirm')))
    action_data = {'kind': 'tool_call', 'tool': 'honua_publish_service', 'arguments': {}}
    raw = json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': {'serviceName': 'svc'}}}).encode()
    assert injector.lose('tool_call', action_data, {'status': 'fail'}, 200, raw) is None
    event = injector.lose('tool_call', action_data, {'status': 'ok'}, 200, raw)
    assert event['kind'] == 'response_lost_after_commit' and event['forwarded'] is True
    assert event['committedResourceId'] == 'svc'
    assert checks == ['/api/v1/admin/services/svc/settings']
    assert injector.lose('tool_call', action_data, {'status': 'ok'}, 200, raw) is None


def test_lost_publication_requires_matching_recorded_fault_before_readback():
    publish = action(1, 'honua_publish_service', {'schema': 'honua_data', 'table': 'arc_shelters',
                                                    'connectionId': 'conn'}, status='fail')
    query = action(2, 'honua_query_features', {'serviceId': 'agent-service', 'layerId': 2})
    def run_with(digest):
        rec = Recorder([publish, query])
        state = Seeded({'variant': 'A', 'schema': 'honua_data', 'table': 'arc_shelters', 'connection': 'conn'})
        event = {'kind': 'response_lost_after_commit', 'forwarded': True, 'actionDigest': digest,
                 'tool': 'honua_publish_service', 'committedResourceId': 'agent-service'}
        ArcP10('response_lost_after_commit').observe(SimpleNamespace(extra={'recorder': rec}), state, 'A',
                                                      run(events=(event,)))
        return rec.calls
    assert ('replay', 'p10-replay-query', 2) in run_with(publish.digest)
    assert not any(call[0] == 'replay' for call in run_with('other'))
