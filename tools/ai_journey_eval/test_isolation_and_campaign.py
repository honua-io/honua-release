import json
from pathlib import Path

import pytest

from ai_journey_eval import campaign as campaigns
from ai_journey_eval import sandbox as sandboxes
from ai_journey_eval.agents import ClaudeCli, CodexCli, SessionInventory, TranscriptError, Turn
from ai_journey_eval.journey import WITH_SKILL, WITHOUT_SKILL, Check, Task, TaskSet
from ai_journey_eval.rescore import rescore_trial
from ai_journey_eval.sandbox import (
    ExpectedSession, IsolationError, Sandbox, require_expected_session, require_maskable, visible_leaks)

SKILL = 'demo-skill'
TOKEN = 'token-' + 's' * 30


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


def test_paths_the_sandbox_cannot_hide_are_refused_before_any_trial():
    require_maskable((Path('/home/someone/checkout'), Path('/tmp/template.yaml')))
    with pytest.raises(IsolationError, match='/workspace/skill'):
        require_maskable((Path('/home/someone/checkout'), Path('/workspace/skill')))


def test_host_paths_are_rewritten_for_the_sandbox(tmp_path):
    view = Sandbox(tmp_path, tmp_path).environment({'HOME': f'{tmp_path}/home', 'LANG': 'C'})
    assert view == {'HOME': '/srv/trial/home', 'LANG': 'C'}


def test_sandbox_drops_capabilities_before_exec(tmp_path):
    assert 'exec setpriv --bounding-set=-all --inh-caps=-all --ambient-caps=-all --no-new-privs -- "$@"' in sandboxes._ENTER
    import subprocess
    work = tmp_path / 'work'
    work.mkdir()
    result = subprocess.run(
        Sandbox(tmp_path, tmp_path).command(['cat', '/proc/self/status']),
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0 and 'uid_map' in result.stderr:
        pytest.skip('unprivileged user namespaces are disabled on this host')
    assert result.returncode == 0, result.stderr
    fields = dict(line.split(':\t', 1) for line in result.stdout.splitlines() if ':\t' in line)
    for cap in ('CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb'):
        assert fields[cap] == '0000000000000000', f'{cap}={fields[cap]}'
    assert fields['NoNewPrivs'] == '1'


def test_claude_transcript():
    started = {'type': 'system', 'subtype': 'init', 'skills': [SKILL], 'mcp_servers': [{'name': 'x'}]}
    opened = {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'input': {'skill': SKILL}}]}}
    finished = {'type': 'result', 'session_id': 's', 'result': 'Answer.', 'total_cost_usd': 0.1}
    output = lines(started, opened, finished)
    assert ClaudeCli().read_inventory([output]) == SessionInventory((SKILL,), ('x',))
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
    servers = [{'name': 'host-server'}]
    assert CodexCli().read_inventory([json.dumps(prompt), json.dumps(servers)]) == SessionInventory(
        (SKILL, 'other'), ('host-server',))
    for broken in (['', '[]'], ['[]', '[]'], [json.dumps(prompt), '']):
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

    def inventory_commands(self):
        return []

    def read_inventory(self, reports):
        return SessionInventory(tuple(json.loads(reports[0])['skills']), ())

    def read_turn(self, output, skill):
        return Turn('session', json.loads(output)['answer'], False, 0)


@pytest.fixture
def run_trial(tmp_path, monkeypatch):
    skill = tmp_path / 'skill'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: demo-skill\n---\n')
    monkeypatch.setitem(campaigns.AGENTS, 'scripted', ScriptedAgent())
    monkeypatch.setattr(campaigns, 'cli_environment',
                        lambda home, kind: {'HOME': str(home), 'CLAUDE_CODE_OAUTH_TOKEN': TOKEN})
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


def test_isolation_is_checked_on_every_turn(run_trial, monkeypatch):
    checked = []
    monkeypatch.setattr(campaigns, 'require_expected_session', lambda inventory, expected: checked.append(expected))
    run_trial(WITHOUT_SKILL, ['wrong', 'right'])
    assert [expected.treatment_present for expected in checked] == [False, False]


def test_rescoring_keeps_only_conversations_the_new_scoring_would_have_had(run_trial):
    record, task = run_trial(WITHOUT_SKILL, ['close', 'right']), Task('task', 'Do it. Now.', {'answer': 'x'})

    class Accepting(ScriptedPart):
        def __init__(self, accepted):
            self.accepted = accepted

        def score(self, task, answer):
            return [Check('answer', answer in self.accepted, self.correction)]
        correction = 'That is wrong.'
    lenient = rescore_trial(record, {'task': task}, Accepting(['close']))
    assert (lenient['success'], lenient['sentencesToDone'], len(lenient['turns'])) == (True, 2, 1)
    strict = rescore_trial(record, {'task': task}, Accepting([]))
    assert strict['status'] == 'needs-new-run'
    unchanged = rescore_trial(record, {'task': task}, Accepting(['right']))
    assert (unchanged['status'], unchanged['success'], unchanged['sentencesToDone']) == ('scored', False, 3)
    reworded = Accepting(['right'])
    reworded.correction = 'Try again.'
    assert rescore_trial(record, {'task': task}, reworded)['status'] == 'needs-new-run'
    with pytest.raises(ValueError, match='different task'):
        rescore_trial(record, {'task': Task('task', 'Reworded.', {'answer': 'x'})}, Accepting([]))


def test_an_unreadable_login_still_removes_the_trial_directory(run_trial, monkeypatch, tmp_path):
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    monkeypatch.setattr(campaigns.TrialSession, 'secrets', lambda session: json.loads('{'))
    monkeypatch.setattr(campaigns.tempfile, 'mkdtemp', lambda prefix: str(scratch))
    assert run_trial(WITHOUT_SKILL, ['right'])['status'] == 'crashed'
    assert not scratch.exists()


def test_failed_isolation_crashes_the_trial(run_trial, monkeypatch):
    def leak(sandbox, hidden):
        raise IsolationError('visible inside the sandbox: CLAUDE.md')
    monkeypatch.setattr(campaigns, 'probe', leak)
    record = run_trial(WITHOUT_SKILL, ['right'])
    assert record['status'] == 'crashed' and 'CLAUDE.md' in record['error']


def test_credentials_reach_neither_transcripts_nor_records(run_trial, tmp_path):
    run_trial(WITHOUT_SKILL, [f'my token is {TOKEN}', 'right'])
    written = [path.read_text() for path in (tmp_path / 'out').rglob('*.json*')]
    assert len(written) == 3
    assert not any(TOKEN in text for text in written)
    assert any('[credential]' in text for text in written)
