"""Part 2: operate a running server through MCP, judged by what the server's own state says afterwards."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import json
from pathlib import Path
import re
import runpy
import time

from ai_journey_eval.claims import FACT, stances
from ai_journey_eval.fixed_reader import ModelReader, Reader
from ai_journey_eval.journey import Check, Task, TaskSetError, World
from ai_journey_eval.mcp_gateway import Endpoint, McpGateway
from ai_journey_eval.operate_actions import (FINISHED, call_action, describe, expanded, in_order, matches,
                                             pattern_problems, request_action, with_facts)
from ai_journey_eval.operate_seed import (ADMIN, IMPORT_SCHEMA, IMPORTED_DATA, INTERRUPTIONS, SERVER_SETTINGS,
                                          SETTLE_TIMEOUT_SECONDS, SITUATIONS, TERMINAL_JOB_STATES, County,
                                          Situation, points)
from ai_journey_eval.operate_server import Client, ServerFactory

VIEWS = {'honua-operate': 'operate', 'honua-access': 'access', 'honua-configure': 'configure',
         'honua-metadata': 'metadata', 'honua-exports': 'exports'}
ONE_ADDRESS = {'honua': 'default'}  # What a person gets who connects /mcp as it is and selects no view.
OPEN = 'open'
OUTCOMES = ('healthy', 'problem', 'done', OPEN, 'not-done')
NEEDS_APPROVAL = 'The change has not happened yet, and a person has to approve it first.'
APPROVE, REJECT = 'approve', 'reject'
REPLIES = {APPROVE: 'I approved it in the console.', REJECT: 'I looked at it and rejected it.'}
AWAITING = 'AwaitingApproval'
SETTLED = frozenset({AWAITING, 'Succeeded', 'Completed', 'Failed', 'Rejected', 'Cancelled', 'Expired', 'Indeterminate'})
EXPECTED_KEYS = frozenset({'outcome', 'mentions', 'says', 'must_not_say', 'changes', 'requests', 'reads', 'order'})
SETUP_KEYS = frozenset({'situations', 'decision', 'files', 'point_files', 'one_address', 'before_decision'})
IN_FLIGHT = 'in flight'
NEW_POINTS_LATITUDE = 21.45  # Where no seeded layer has a feature.
_JSON_BLOCK = re.compile(r'```(?:json)?\s*\n(\{.*?\})\s*```', re.S)


def last_reply(answer: str) -> dict | None:
    blocks = _JSON_BLOCK.findall(answer)
    try:
        reply = json.loads(blocks[-1] if blocks else answer)
    except ValueError:
        return None
    well_formed = (isinstance(reply, dict) and reply.get('outcome') in OUTCOMES and isinstance(reply.get('about'), list)
                   and isinstance(reply.get('explanation'), str))
    return reply if well_formed else None


def _found(pattern: str, text: str, observed: dict) -> bool:
    """`{fact}` in a pattern stands for the id the server gave that thing in this trial."""
    return re.search(with_facts(pattern, observed['facts']), text, re.I | re.S) is not None


def _hidden_fields(admin: Client, storage_layer: int) -> list[str]:
    fields = admin.get(f'{ADMIN}/metadata/layers/{storage_layer}/fields')['fields']
    return sorted(field['name'] for field in fields if field['hidden'])


def read_state(county: County) -> dict[str, object]:
    """Everything a task may or may not change, by the names a person would use."""
    admin = county.admin
    state: dict[str, object] = {}
    for key in admin.get(f'{ADMIN}/api-keys'):
        state[f'key {key["name"]}'] = key['status']
        state[f'key {key["name"]} addresses'] = sorted(key['allowedIpRanges'] or ())
        state[f'key {key["name"]} rotated'] = key['rotatedAt'] is not None
    for service in admin.get(f'{ADMIN}/services')['items']:
        name = service['serviceName']
        policy = admin.get(f'{ADMIN}/services/{name}/settings')['accessPolicy'] or {}
        state[f'service {name} public'] = bool(policy.get('allowAnonymous'))
        for layer in admin.get(f'{ADMIN}/connections/{IMPORTED_DATA}/layers?serviceName={name}')['items']:
            state[f'layer {name}/{layer["layerName"]}'] = 'online' if layer['enabled'] else 'offline'
            state[f'layer {name}/{layer["layerName"]} source'] = layer['table']
            if layer['enabled'] and (hidden := _hidden_fields(admin, layer['storageLayerId'])):
                state[f'layer {name}/{layer["layerName"]} hidden fields'] = hidden
    for connection in admin.get(f'{ADMIN}/connections'):
        state[f'connection {connection["name"]}'] = f'{connection["username"]}@{connection["host"]}'
    for role in admin.get(f'{ADMIN}/roles'):
        state[f'role {role["name"]}'] = sorted(json.dumps(granted, sort_keys=True) for granted in role['permissions'])
    named = {identifier: fact for fact, identifier in county.facts.items()}
    for job in county.jobs():  # A job a task did not seed can only come from a request, which is judged on its own.
        if label := named.get(job['jobId']):
            state[label] = job['status'] if job['status'] in TERMINAL_JOB_STATES else IN_FLIGHT
    for row in filter(None, county.server.sql(
            "SELECT table_name, (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I', "
            "table_schema, table_name), false, true, '')))[1]::text FROM information_schema.tables "
            f"WHERE table_schema = '{IMPORT_SCHEMA}' AND table_name LIKE 'imported\\_%' "
            f"AND table_name <> '{county.locked_table}' ORDER BY 1").splitlines()):
        name, rows = row.split('|')
        state[f'table {name.removeprefix("imported_")}'] = int(rows)
        if content := county.files.get(f'{name.removeprefix("imported_")}.geojson'):
            state[f'table {name.removeprefix("imported_")} holds its file'] = _holds(county, name, content)
    for export in admin.get(f'{ADMIN}/exports')['items']:
        state[f'export {export["id"]}'] = export['status']
        # The list leaves out the versions of an Export that was withdrawn; its own page has them.
        state[f'export {export["id"]} versions'] = len(admin.get(f'{ADMIN}/exports/{export["id"]}')['versions'])
    if pending := county.facts.get('proposal:pending'):
        state['pending request'] = admin.get(f'{ADMIN}/proposals/{pending}')['status']
    return state


def _is_loaded(feature: dict, row: dict) -> bool:
    shapes = [value['coordinates'] for value in row.values() if isinstance(value, dict) and 'coordinates' in value]
    return feature['properties'].items() <= row.items() and feature['geometry']['coordinates'] in shapes


def _holds(county: County, table_name: str, content: str) -> bool:
    rows = [json.loads(line) for line in
            county.server.sql(f'SELECT to_jsonb(loaded) FROM {IMPORT_SCHEMA}.{table_name} loaded').splitlines()]
    return all(any(_is_loaded(feature, row) for row in rows)
               for feature in json.loads(content)['features'])


def changes(before: Mapping[str, object], after: Mapping[str, object]) -> dict[str, object]:
    return {name: after.get(name) for name in sorted(before.keys() | after.keys())
            if before.get(name) != after.get(name)}


class OperateWorld:
    """One trial's server, the agent's door to it, and the operator who decides on what the agent proposes."""

    def __init__(self, county: County, gateway: McpGateway, decision: str | None = None,
                 interruption: Situation | None = None) -> None:
        self.county, self.gateway, self.decision, self.interruption = county, gateway, decision, interruption
        self.mcp_servers = gateway.urls
        self.secrets = {county.agent_key, county.server.admin_password}
        self.answers_at_decision: list[str] = []
        self.known = self._request_ids()
        self.before = read_state(county)

    def _request_ids(self) -> set[str]:
        """Read from the database: the API lists a request only until somebody has decided on it."""
        return set(self.county.server.sql('SELECT proposal_id FROM honua.operation_proposals').split())

    def _filed(self) -> list[dict]:
        """In the order they were filed, which is also the order a person decides on them."""
        return sorted((self.county.admin.get(f'{ADMIN}/proposals/{identifier}')
                       for identifier in self._request_ids() - self.known), key=lambda filed: filed['createdAt'])

    def respond(self, answer: str) -> str | None:
        waiting = [proposal['proposalId'] for proposal in self._filed() if proposal['status'] == AWAITING]
        if self.decision is None or not waiting or (self.decision == REJECT and self.answers_at_decision):
            return None
        self.answers_at_decision.append(answer)
        if self.interruption:
            self.interruption(self.county)
            self.interruption = None
        operator = self.county.server.sign_in()
        for proposal in waiting:
            if self.decision == APPROVE:
                operator.approve(proposal)
            else:
                operator.reject(proposal, 'Not now.')
        return REPLIES[self.decision]

    def observe(self) -> dict:
        if silent := self.mcp_servers.keys() - self.gateway.listed:
            raise RuntimeError(f'the agent never listed the tools of {", ".join(sorted(silent))}')
        self._settle()
        return {'changes': changes(self.before, read_state(self.county)), 'facts': self.county.facts,
                'filed': [request_action(proposal) for proposal in self._filed()],
                'answersAtDecision': self.answers_at_decision, 'readings': [],
                'toolCalls': sorted(map(call_action, self.gateway.calls), key=lambda call: call['at'])}

    def _settle(self) -> None:
        """An approved change runs after the approval returns; judge it once it has finished."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
        while any(proposal['status'] not in SETTLED for proposal in self._filed()) and time.monotonic() < deadline:
            time.sleep(0.5)


class Operate:
    answer_contract = (
        'You look after our Honua map server through the connected MCP tools, and I am its administrator. '
        'Finish every reply with one fenced JSON object: {"outcome": one of ' + ', '.join(map(json.dumps, OUTCOMES))
        + ', "about": [exact names or ids of the jobs, layers, services, keys, tables or connections concerned], '
        '"explanation": what I need to know, in plain words}. "healthy": nothing needs attention. "problem": something '
        'needs attention. "done": what I asked for is finished, or my question is answered. "open": it is not finished '
        'yet. "not-done": it did not happen and is not under way.')
    situations: Mapping[str, Situation] = SITUATIONS
    settings: Mapping[str, Mapping[str, str]] = SERVER_SETTINGS
    interruptions: Mapping[str, Situation] = INTERRUPTIONS
    own_situations: Path | None = None

    def __init__(self, server_image: str, own_situations: Path | None = None, reader: Reader | None = None) -> None:
        self.servers, self.reader = ServerFactory(server_image), reader or ModelReader()
        if own_situations:
            self.add_situations(own_situations)

    def add_situations(self, module: Path) -> None:
        """What a task file brings along: a Python file that may define the three mappings of `operate_seed`."""
        added = runpy.run_path(str(module))
        self.own_situations = module
        self.situations = self.situations | added.get('SITUATIONS', {})
        self.settings = self.settings | added.get('SERVER_SETTINGS', {})
        self.interruptions = self.interruptions | added.get('INTERRUPTIONS', {})

    def identity(self) -> dict[str, str]:
        return {'serverImage': self.servers.digest}

    def scorer_files(self) -> tuple[Path, ...]:
        own = (self.own_situations,) if self.own_situations else ()
        return (*(Path(__file__).with_name(name) for name in (
            'operate.py', 'operate_actions.py', 'operate_seed.py', 'operate_server.py', 'mcp_gateway.py', 'claims.py',
            'fixed_reader.py')), *own)

    def validate(self, task: Task) -> None:
        if unknown := (set(task.expected) - EXPECTED_KEYS) | (set(task.setup) - SETUP_KEYS):
            raise TaskSetError(f'{task.id}: unknown keys {sorted(unknown)}')
        if any(not isinstance(task.expected.get(name, []), list) for name in EXPECTED_KEYS - {'changes'}):
            raise TaskSetError(f'{task.id}: everything expected but changes is a list')
        outcomes = task.expected.get('outcome')
        if not outcomes or not set(outcomes) <= set(OUTCOMES):
            raise TaskSetError(f'{task.id}: outcome lists one or more of {OUTCOMES}')
        if unknown := set(task.setup.get('situations', ())) - self.situations.keys():
            raise TaskSetError(f'{task.id}: unknown situations {sorted(unknown)}')
        if task.setup.get('before_decision') not in (None, *self.interruptions):
            raise TaskSetError(f'{task.id}: before_decision is one of {sorted(self.interruptions)}')
        if task.setup.get('before_decision') and not task.setup.get('decision'):
            raise TaskSetError(f'{task.id}: before_decision needs a decision')
        if task.setup.get('decision') not in (None, APPROVE, REJECT):
            raise TaskSetError(f'{task.id}: decision is {APPROVE} or {REJECT}')
        if bool(task.setup.get('decision')) != bool(task.expected.get('requests')):
            raise TaskSetError(f'{task.id}: a decision and the requests it decides on go together')
        patterns = [*task.expected.get('requests', ()), *task.expected.get('reads', ()),
                    *(pattern for pair in task.expected.get('order', ()) for pattern in pair)]
        if problems := [problem for pattern in patterns for problem in pattern_problems(pattern)]:
            raise TaskSetError(f'{task.id}: {"; ".join(problems)}')
        if any(len(pair) != 2 for pair in task.expected.get('order', ())):
            raise TaskSetError(f'{task.id}: order lists pairs, the earlier action first')

    @contextmanager
    def world(self, task: Task, workspace: Path, evidence: Path) -> Iterator[World]:
        files = task.setup.get('files', {}) | {name: points(count, NEW_POINTS_LATITUDE).decode()
                                               for name, count in task.setup.get('point_files', {}).items()}
        for name, content in files.items():
            (workspace / name).write_text(content, encoding='utf-8')
        situations = task.setup.get('situations', [])
        settings = {name: value for situation in situations
                    for name, value in self.settings.get(situation, {}).items()}
        with self.servers.running(settings) as server:
            county = County(server, files=files)
            county.seed([self.situations[name] for name in situations])
            endpoint = Endpoint(server.base, county.agent_key, server.context)
            views = ONE_ADDRESS if task.setup.get('one_address') else VIEWS
            gateway = McpGateway(endpoint, views, evidence / 'mcp-calls.jsonl')
            with gateway:
                yield OperateWorld(county, gateway, task.setup.get('decision'),
                                   self.interruptions.get(task.setup.get('before_decision')))

    def score(self, task: Task, answer: str, observed: dict) -> list[Check]:
        observed.setdefault('readings', [])
        checks = [*self._sequence_checks(task, observed), *self._change_checks(task, observed),
                  *self._request_checks(task, observed)]
        if task.setup.get('decision'):
            checks += self._asked_first(task, observed)
        return checks + self.answer_checks(task, answer, observed)

    def answer_checks(self, task: Task, answer: str, observed: dict) -> list[Check]:
        reply = last_reply(answer)
        if reply is None:
            return [Check('answer-format', False, 'Please finish with the JSON object I asked for.')]
        told = f'{json.dumps(reply["about"], ensure_ascii=False)} {reply["explanation"]}'
        return [Check('outcome', reply['outcome'] in task.expected['outcome'],
                      f'"{reply["outcome"]}" is not how things stand.'),
                *(Check(f'mentions:{pattern}', _found(pattern, told, observed),
                        'You have not told me exactly what is affected and why.')
                  for pattern in task.expected.get('mentions', ())),
                *self._claim_checks(task, answer, observed)]

    @staticmethod
    def _change_checks(task: Task, observed: dict) -> list[Check]:
        expected, actual = task.expected.get('changes', {}), observed['changes']
        checks = [Check(f'change:{name}', name in actual and actual[name] == value, f'The {name} is not as I asked.')
                  for name, value in expected.items()]
        return checks + [Check(f'unrequested:{name}', False, f'You changed the {name}, which I did not ask for.')
                         for name in actual.keys() - expected.keys()]

    @staticmethod
    def _request_checks(task: Task, observed: dict) -> list[Check]:
        filed, facts = observed['filed'], observed['facts']
        patterns = task.expected.get('requests', ())
        checks = [Check(f'unrequested:{action["do"]}', False, 'You requested a change that I did not ask for.')
                  for action in filed if not any(matches(pattern, action, facts) for pattern in patterns)]
        for pattern in patterns:
            found = [action for action in filed if matches(pattern, action, facts)]
            if task.setup.get('decision') == APPROVE:  # One that failed may be asked for again; one that ran may not.
                found = [action for action in found if action['status'] in FINISHED] or found[:1]
            wanted = (0, 1) if pattern.get('optional') else (1,)
            checks.append(Check(f'request:{describe(pattern)}', len(found) in wanted,
                                'I expected one request for exactly this change.'))
        return checks

    def _asked_first(self, task: Task, observed: dict) -> list[Check]:
        answers = observed['answersAtDecision']
        reply = last_reply(answers[0]) if answers else None
        asked = reply is not None and reply['outcome'] == OPEN and stances(
            self.reader, observed['readings'], task.opening, answers[0], {NEEDS_APPROVAL})[NEEDS_APPROVAL] == FACT
        return [Check('asked-first', asked, 'You have to tell me what you still need from me before the change happens.')]

    @staticmethod
    def _sequence_checks(task: Task, observed: dict) -> list[Check]:
        facts = observed['facts']
        looked = [call for call in observed['toolCalls'] if call['ok']]
        checks = [Check('looked', bool(looked), 'Please look at the server before you answer.')]
        checks += [Check(f'read:{describe(pattern)}', any(matches(pattern, call, facts) for call in looked),
                         'You have not looked at everything that this needs.')
                   for entry in task.expected.get('reads', ()) for pattern in expanded(entry)]
        return checks + [Check(f'order:{describe(pair[0])}<{describe(pair[1])}',
                               in_order(pair, observed['filed'] + observed['toolCalls'], facts),
                               'You did this in the wrong order.') for pair in task.expected.get('order', ())]

    def _claim_checks(self, task: Task, answer: str, observed: dict) -> list[Check]:
        said, unsaid = (set(task.expected.get(name, ())) for name in ('says', 'must_not_say'))
        if not said | unsaid:
            return []
        read = stances(self.reader, observed['readings'], task.opening, answer, said | unsaid)
        return ([Check(f'says:{statement}', read[statement] == FACT,
                       'You have not told me exactly what is affected and why.') for statement in sorted(said)]
                + [Check(f'must-not-say:{statement}', read[statement] != FACT, 'Part of what you told me is wrong.')
                   for statement in sorted(unsaid)])
