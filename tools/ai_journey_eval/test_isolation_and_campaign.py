import json
from pathlib import Path

import pytest

from ai_journey_eval import campaign as campaigns
from ai_journey_eval import sandbox as sandboxes
from ai_journey_eval.agents import ClaudeCli, CodexCli, SessionInventory, TranscriptError, Turn
from ai_journey_eval.journey import WITH_SKILL, WITHOUT_SKILL, Check, Task, TaskSet
from ai_journey_eval.sandbox import ExpectedSession, IsolationError, Sandbox, require_expected_session, visible_leaks

SKILL = 'demo-skill'


def lines(*events):
    return '\n'.join(map(json.dumps, events))


@pytest.mark.parametrize('present,inventory,problem', [
    (False, SessionInventory((SKILL,), ()), 'loaded in the without-skill arm'),
    (True, SessionInventory((), ()), 'missing from the with-skill arm'),
    (True, SessionInventory((SKILL, 'host-skill'), ()), 'host skills loaded: host-skill'),
    (False, SessionInventory((), ('host-server',)), 'unplanned MCP servers'),
])
def test_contaminated_sessions_are_refused(present, inventory, problem):
    with pytest.raises(IsolationError, match=problem):
        require_expected_session(inventory, ExpectedSession(SKILL, present, frozenset({'host-skill'})))


def test_clean_sessions_are_accepted():
    require_expected_session(SessionInventory(('built-in',), ()), ExpectedSession(SKILL, False, frozenset({'host'})))
    require_expected_session(SessionInventory((SKILL,), ()), ExpectedSession(SKILL, True, frozenset({SKILL})))


def test_probe_output_lists_leaks_and_truncation_is_not_clean():
    assert visible_leaks('/home/me/CLAUDE.md\nprobe-complete\n') == ['/home/me/CLAUDE.md']
    assert visible_leaks('probe-complete\n') == []
    for incomplete in ('', '/home/me/CLAUDE.md\n'):
        with pytest.raises(IsolationError, match='did not finish'):
            visible_leaks(incomplete)


def test_probe_fails_when_the_namespace_cannot_start(monkeypatch, tmp_path):
    monkeypatch.setattr(sandboxes, '_NAMESPACE', ('false',))
    with pytest.raises(IsolationError, match='probe failed'):
        sandboxes.probe(Sandbox(tmp_path, tmp_path), [])


def test_host_paths_are_rewritten_for_the_sandbox(tmp_path):
    view = Sandbox(tmp_path, tmp_path).environment({'HOME': f'{tmp_path}/home', 'LANG': 'C'})
    assert view == {'HOME': '/srv/trial/home', 'LANG': 'C'}


def test_claude_transcript():
    started = {'type': 'system', 'subtype': 'init', 'skills': [SKILL], 'mcp_servers': [{'name': 'x'}]}
    opened = {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'input': {'skill': SKILL}}]}}
    finished = {'type': 'result', 'session_id': 's', 'result': 'Answer.', 'total_cost_usd': 0.1}
    output = lines(started, opened, finished)
    assert ClaudeCli().read_inventory(output) == SessionInventory((SKILL,), ('x',))
    turn = ClaudeCli().read_turn(output, SKILL)
    assert (turn.session, turn.answer, turn.skill_opened, turn.tool_calls) == ('s', 'Answer.', True, 1)
    for broken in ('', 'not json', lines(started), lines(finished | {'is_error': True})):
        with pytest.raises(TranscriptError):
            ClaudeCli().read_turn(broken, SKILL)


def test_codex_transcript():
    def item(**fields):
        return {'type': 'item.completed', 'item': fields}
    started, done = {'type': 'thread.started', 'thread_id': 't'}, {'type': 'turn.completed', 'usage': {}}
    read = item(type='command_execution', command=f'cat {SKILL}/SKILL.md', aggregated_output='ok')
    answer = item(type='agent_message', text='Answer.')
    turn = CodexCli().read_turn(lines(started, read, answer, done), SKILL)
    assert (turn.session, turn.answer, turn.skill_opened, turn.tool_calls) == ('t', 'Answer.', True, 1)
    blocked = item(type='command_execution', command='ls', aggregated_output='bwrap: loopback: Failed RTM_NEWADDR')
    for broken in (lines(started, answer), lines(started, done), lines(started, blocked, answer, done)):
        with pytest.raises(TranscriptError):
            CodexCli().read_turn(broken, SKILL)


def test_codex_inventory():
    text = f'### Available skills\n- {SKILL}: Does it. (file: r1/{SKILL}/SKILL.md)\n- other: (file: r0/other/SKILL.md)'
    prompt = [{'type': 'message', 'content': [{'type': 'input_text', 'text': text}]}]
    assert CodexCli().read_inventory(json.dumps(prompt)).skills == (SKILL, 'other')
    for broken in ('', '[]'):
        with pytest.raises(TranscriptError):
            CodexCli().read_inventory(broken)


class ScriptedPart:
    answer_contract = 'Answer briefly.'

    def prepare_workspace(self, workspace):
        (workspace / 'input.txt').write_text('input')

    def score(self, task, answer):
        return [Check('answer', answer == 'right', 'That is wrong.')]


class ScriptedAgent:
    name, credential_kind, skill_directory = 'scripted', 'claude-cli', '.claude/skills'

    def installation(self):
        return Path('/'), 'agent'

    def turn_arguments(self, session):
        return ['turn']

    def inventory_arguments(self):
        return None

    def read_inventory(self, output):
        return SessionInventory(tuple(json.loads(output)['skills']), ())

    def read_turn(self, output, skill):
        return Turn('session', json.loads(output)['answer'], False, 0)


@pytest.fixture
def run_trial(tmp_path, monkeypatch):
    skill = tmp_path / 'skill'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: demo-skill\n---\n')
    monkeypatch.setitem(campaigns.AGENTS, 'scripted', ScriptedAgent())
    monkeypatch.setattr(campaigns, 'cli_environment', lambda home, kind: {'HOME': str(home)})
    monkeypatch.setattr(campaigns, 'probe', lambda sandbox, hidden: None)

    def run(arm, answers):
        remaining = iter(answers)

        def execute(session, arguments, prompt):
            staged = session.workspace / '.claude/skills' / SKILL / 'SKILL.md'
            return json.dumps({'answer': next(remaining), 'skills': [SKILL] if staged.is_file() else []})
        monkeypatch.setattr(campaigns.TrialSession, 'execute', execute)
        task_set = TaskSet(SKILL, (Task('task', 'Do it. Now.', {'answer': 'right'}),))
        planned, = campaigns.plan_trials(task_set, [('scripted', arm)], range(1, 2))
        setup = campaigns.Campaign(ScriptedPart(), task_set, skill, (), tmp_path / 'out')
        return campaigns.Trial(setup, planned).run()
    return run


def test_right_first_answer_succeeds_with_the_opening_sentences_only(run_trial):
    record = run_trial(WITH_SKILL, ['right'])
    assert (record['status'], record['success'], record['sentencesToDone']) == ('scored', True, 2)
    assert record['inventory']['skills'] == [SKILL]


def test_corrections_cost_sentences_and_are_not_success(run_trial):
    record = run_trial(WITHOUT_SKILL, ['wrong', 'right'])
    assert (record['success'], record['sentencesToDone']) == (False, 3)


def test_never_right_is_scored_without_a_sentence_count(run_trial):
    record = run_trial(WITHOUT_SKILL, ['wrong'] * 3)
    assert (record['status'], record['success'], record['sentencesToDone']) == ('scored', False, None)


def test_agent_crash_is_recorded_as_crashed(run_trial):
    record = run_trial(WITHOUT_SKILL, [])
    assert (record['status'], record['success'], record['sentencesToDone']) == ('crashed', False, None)


def test_failed_isolation_crashes_the_trial(run_trial, monkeypatch):
    def leak(sandbox, hidden):
        raise IsolationError('visible inside the sandbox: CLAUDE.md')
    monkeypatch.setattr(campaigns, 'probe', leak)
    record = run_trial(WITHOUT_SKILL, ['right'])
    assert record['status'] == 'crashed' and 'CLAUDE.md' in record['error']


def test_credentials_are_removed_from_transcripts():
    session = object.__new__(campaigns.TrialSession)
    session.secrets = campaigns._credential_strings({'token': 's' * 30, 'kind': 'oauth'})
    assert session.redact('before ' + 's' * 30) == 'before [credential]'
