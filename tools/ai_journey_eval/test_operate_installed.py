from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_journey_eval import operate, operate_installed
from ai_journey_eval.journey import Task, TaskSetError, load_task_set
from ai_journey_eval.operate_installed import InstalledCounty, OperateInstalled, PersonDecides, read_key

AGENT_KEY = 'hnua_agent-secret'
PART = OperateInstalled.__new__(OperateInstalled)


class SharedServer:
    """The parts of an installation the module reads; `answers` maps a path to what it returns next."""
    admin_password = 'harness-key'

    def __init__(self, answers):
        self.admin, self.answers, self.sent = self, answers, []

    def get(self, path):
        answer = self.answers[path.removeprefix('/api/v1/admin')]
        return answer.pop(0) if isinstance(answer, Remaining) and len(answer) > 1 else (
            answer[0] if isinstance(answer, Remaining) else answer)

    def send(self, method, path, body=None):
        self.sent.append((method, path.removeprefix('/api/v1/admin')))


class Remaining(list):
    """Answers given one after another; the last one stays."""


def proposal(identifier, agent='operate-eval-agent', age=timedelta()):
    return {'proposalId': identifier, 'requestedByAgentName': agent,
            'createdAt': (datetime.now(timezone.utc) - age).isoformat()}


def county(answers):
    keys = [{'name': 'someone', 'keyPrefix': 'hnua_other'}, {'name': 'operate-eval-agent', 'keyPrefix': 'hnua_agent'}]
    return InstalledCounty(SharedServer({'/api-keys': keys} | answers), agent_key=AGENT_KEY,
                           since=datetime.now(timezone.utc) - timedelta(minutes=1))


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


def test_only_this_trials_requests_count_and_they_are_remembered_once_decided():
    installed = county({'/proposals': Remaining([
        {'proposals': [proposal('mine'), proposal('theirs', 'someone'), proposal('old', age=timedelta(hours=1))]},
        {'proposals': []}])})
    assert installed.request_ids() == {'mine'}
    assert installed.request_ids() == {'mine'}


def test_a_reset_removes_only_what_carries_the_prefix():
    connection = operate_installed._CONNECTION.removeprefix('/api/v1/admin')
    installed = county({
        '/exports': {'items': [
            {'id': 'eval-parcels', 'status': 'ready', 'source': {'serviceId': 'eval_parcels'}},
            {'id': 'parcels', 'status': 'ready', 'source': {'serviceId': 'parcels'}}]},
        '/services': {'items': [{'serviceName': 'parcels'}, {'serviceName': 'eval_parcels'}]},
        f'{connection}/layers?serviceName=eval_parcels': Remaining([
            {'items': [{'storageLayerId': 7, 'layerName': 'eval_parcels'}]}, {'items': []}]),
        f'{connection}/tables': Remaining([
            {'tables': [{'schema': 'honua_data', 'table': 'imported_parcels'},
                        {'schema': 'honua_data', 'table': 'imported_eval_parcels'}]}, {'tables': []}])})
    installed.reset()
    assert installed.server.sent == [('DELETE', '/exports/eval-parcels'), ('DELETE', f'{connection}/layers/7'),
                                     ('DELETE', f'{connection}/tables/honua_data/imported_eval_parcels')]


@pytest.mark.parametrize('decision,status,reply', [
    ('approve', 'Succeeded', 'I approved it in the console.'),
    ('reject', 'Rejected', 'I looked at it and rejected it.'),
    ('approve', 'Rejected', None),
    ('reject', 'Succeeded', None),
])
def test_the_person_must_decide_as_the_task_says(monkeypatch, capsys, decision, status, reply):
    monkeypatch.setattr(operate, 'read_state', lambda _: {})
    monkeypatch.setattr(operate_installed, 'POLL_SECONDS', 0)
    waiting = {'proposalId': 'mine', 'status': 'AwaitingApproval', 'summary': 'Publish eval_transit'}
    installed = county({'/proposals': Remaining([{'proposals': []}, {'proposals': [proposal('mine')]}]),
                        '/proposals/mine': Remaining([waiting, waiting, waiting | {'status': status}])})
    world = PersonDecides(installed, type('Door', (), {'urls': {}, 'refused_at_edge': []})(), {'decision': decision})
    if reply is None:
        with pytest.raises(RuntimeError, match='the task needs the person to'):
            world.respond('')
    else:
        assert world.respond('') == reply
    assert f'{decision.upper()} in Console Approvals: mine' in capsys.readouterr().out


def test_a_block_before_the_server_is_not_the_agents_failure(monkeypatch):
    monkeypatch.setattr(operate, 'read_state', lambda _: {})
    door = type('Door', (), {'urls': {}, 'refused_at_edge': ['tools/call: 403']})()
    with pytest.raises(RuntimeError, match='blocked before the server'):
        PersonDecides(county({'/proposals': {'proposals': []}}), door, {}).observe()


def test_the_shipped_tasks_fit_a_shared_server():
    tasks = load_task_set(Path(__file__).parent / 'tasks/operate-installed.yaml').tasks
    for task in tasks:
        PART.validate(task)
        assert all('eval_' in name for name in task.expected.get('changes', {}))
    with pytest.raises(TaskSetError):
        PART.validate(Task('task', 'Look.', {'outcome': ['done']}, {'situations': ['missing-table']}))
