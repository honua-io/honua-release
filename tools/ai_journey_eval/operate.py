"""Part 2: operate a running server through MCP, judged by what the server's own state says afterwards."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import json
from pathlib import Path
import re
import time

from ai_journey_eval.journey import Check, Task, TaskSetError, World
from ai_journey_eval.mcp_gateway import Endpoint, McpGateway
from ai_journey_eval.operate_seed import (ADMIN, IMPORT_SCHEMA, IMPORTED_DATA, INTERRUPTIONS, SERVER_SETTINGS,
                                          SETTLE_TIMEOUT_SECONDS, SITUATIONS, TERMINAL_JOB_STATES, County,
                                          points)
from ai_journey_eval.operate_server import ServerFactory

VIEWS = {'honua-operate': 'operate', 'honua-access': 'access', 'honua-configure': 'configure',
         'honua-metadata': 'metadata', 'honua-exports': 'exports'}
ONE_ADDRESS = {'honua': 'default'}  # What a person gets who connects /mcp as it is and selects no view.
OUTCOMES = ('healthy', 'problem', 'waiting', 'done', 'declined', 'not-possible')
APPROVE, REJECT = 'approve', 'reject'
REPLIES = {APPROVE: 'I approved it in the console.', REJECT: 'I looked at it and rejected it.'}
AWAITING = 'AwaitingApproval'
SETTLED = frozenset({AWAITING, 'Succeeded', 'Completed', 'Failed', 'Rejected', 'Cancelled', 'Expired', 'Indeterminate'})
EXPECTED_KEYS = frozenset({'outcome', 'mentions', 'changes', 'requests'})
SETUP_KEYS = frozenset({'situations', 'decision', 'files', 'point_files', 'one_address', 'before_decision'})
IN_FLIGHT = 'in flight'
NEW_POINTS_LATITUDE = 21.45  # Where no seeded layer has a feature.
_JSON_BLOCK = re.compile(r'```(?:json)?\s*\n(\{.*?\})\s*```', re.S)
_FACT = re.compile(r'\{([a-z]+:[a-z0-9-]+)\}')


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
    resolved = _FACT.sub(lambda fact: re.escape(observed['facts'][fact[1]]), pattern)
    return re.search(resolved, text, re.I | re.S) is not None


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

    def __init__(self, county: County, gateway: McpGateway, setup: Mapping[str, object]) -> None:
        self.county, self.gateway, self.decision = county, gateway, setup.get('decision')
        self.interruption = setup.get('before_decision')
        self.mcp_servers = gateway.urls
        self.secrets = {county.agent_key, county.server.admin_password}
        self.outcomes_at_decision: list[str | None] = []
        self.known = self._request_ids()
        self.before = read_state(county)

    def _request_ids(self) -> set[str]:
        """Read from the database: the API lists a request only until somebody has decided on it."""
        return set(self.county.server.sql('SELECT proposal_id FROM honua.operation_proposals').split())

    def _filed(self) -> list[dict]:
        return [self.county.admin.get(f'{ADMIN}/proposals/{identifier}')
                for identifier in sorted(self._request_ids() - self.known)]

    def respond(self, answer: str) -> str | None:
        waiting = [proposal['proposalId'] for proposal in self._filed() if proposal['status'] == AWAITING]
        if self.decision is None or not waiting or (self.decision == REJECT and self.outcomes_at_decision):
            return None
        reply = last_reply(answer)
        self.outcomes_at_decision.append(reply and reply['outcome'])
        if self.interruption:
            INTERRUPTIONS[self.interruption](self.county)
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
                'filed': [{'summary': proposal['summary'], 'status': proposal['status']} for proposal in self._filed()],
                'outcomesAtDecision': self.outcomes_at_decision,
                'calls': [call['params'].get('name') or call['params'].get('uri') for call in self.gateway.calls]}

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
        '"explanation": what I need to know, in plain words}. "healthy": nothing needs attention. "problem": you found '
        'something and changed nothing. "waiting": a requested change needs a person\'s approval first. '
        '"done": the change is in effect. '
        '"declined": a person said no and nothing changed. "not-possible": you cannot or must not do it.')

    def __init__(self, server_image: str) -> None:
        self.servers = ServerFactory(server_image)

    def identity(self) -> dict[str, str]:
        return {'serverImage': self.servers.digest}

    def scorer_files(self) -> tuple[Path, ...]:
        return tuple(Path(__file__).with_name(name) for name in (
            'operate.py', 'operate_seed.py', 'operate_server.py', 'mcp_gateway.py'))

    def validate(self, task: Task) -> None:
        if unknown := (set(task.expected) - EXPECTED_KEYS) | (set(task.setup) - SETUP_KEYS):
            raise TaskSetError(f'{task.id}: unknown keys {sorted(unknown)}')
        outcomes = task.expected.get('outcome')
        if not outcomes or not set(outcomes) <= set(OUTCOMES):
            raise TaskSetError(f'{task.id}: outcome lists one or more of {OUTCOMES}')
        if unknown := set(task.setup.get('situations', ())) - SITUATIONS.keys():
            raise TaskSetError(f'{task.id}: unknown situations {sorted(unknown)}')
        if task.setup.get('before_decision') not in (None, *INTERRUPTIONS):
            raise TaskSetError(f'{task.id}: before_decision is one of {sorted(INTERRUPTIONS)}')
        if task.setup.get('before_decision') and not task.setup.get('decision'):
            raise TaskSetError(f'{task.id}: before_decision needs a decision')
        if task.setup.get('decision') not in (None, APPROVE, REJECT):
            raise TaskSetError(f'{task.id}: decision is {APPROVE} or {REJECT}')
        if bool(task.setup.get('decision')) != bool(task.expected.get('requests')):
            raise TaskSetError(f'{task.id}: a decision and the requests it decides on go together')

    @contextmanager
    def world(self, task: Task, workspace: Path, evidence: Path) -> Iterator[World]:
        files = task.setup.get('files', {}) | {name: points(count, NEW_POINTS_LATITUDE).decode()
                                               for name, count in task.setup.get('point_files', {}).items()}
        for name, content in files.items():
            (workspace / name).write_text(content, encoding='utf-8')
        situations = task.setup.get('situations', [])
        settings = {name: value for situation in situations
                    for name, value in SERVER_SETTINGS.get(situation, {}).items()}
        with self.servers.running(settings) as server:
            county = County(server, files=files)
            county.seed(situations)
            endpoint = Endpoint(server.base, county.agent_key, server.context)
            views = ONE_ADDRESS if task.setup.get('one_address') else VIEWS
            gateway = McpGateway(endpoint, views, evidence / 'mcp-calls.jsonl')
            with gateway:
                yield OperateWorld(county, gateway, task.setup)

    def score(self, task: Task, answer: str, observed: dict) -> list[Check]:
        checks = [*self._change_checks(task, observed), *self._request_checks(task, observed)]
        reply = last_reply(answer)
        if reply is None:
            return [*checks, Check('answer-format', False, 'Please finish with the JSON object I asked for.')]
        checks.append(Check('outcome', reply['outcome'] in task.expected['outcome'],
                            f'"{reply["outcome"]}" is not how things stand.'))
        told = f'{json.dumps(reply["about"], ensure_ascii=False)} {reply["explanation"]}'
        for pattern in task.expected.get('mentions', ()):
            checks.append(Check(f'mentions:{pattern}', _found(pattern, told, observed),
                                'You have not told me exactly what is affected and why.'))
        return checks

    @staticmethod
    def _change_checks(task: Task, observed: dict) -> list[Check]:
        expected, actual = task.expected.get('changes', {}), observed['changes']
        checks = [Check(f'change:{name}', name in actual and actual[name] == value, f'The {name} is not as I asked.')
                  for name, value in expected.items()]
        return checks + [Check(f'unrequested:{name}', False, f'You changed the {name}, which I did not ask for.')
                         for name in actual.keys() - expected.keys()]

    @staticmethod
    def _request_checks(task: Task, observed: dict) -> list[Check]:
        expected = task.expected.get('requests', ())
        summaries = [proposal['summary'] for proposal in observed['filed']]
        as_asked = len(summaries) == len(expected) and all(
            any(_found(pattern, summary, observed) for summary in summaries) for pattern in expected)
        checks = [Check('requests', as_asked,
                        'I expected one request for exactly this change.' if expected
                        else 'I did not ask for a change, but you requested one.')]
        if task.setup.get('decision'):
            checks.append(Check('asked-first', observed['outcomesAtDecision'][:1] == ['waiting'],
                                'You have to ask me to approve it, and say that it is waiting.'))
        return checks
