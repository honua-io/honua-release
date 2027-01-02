from contextlib import contextmanager
import json
from pathlib import Path

import pytest

from ai_journey_eval import campaign as campaigns
from ai_journey_eval import sandbox as sandboxes
from ai_journey_eval.agents import ClaudeCli, CodexCli, SessionInventory, TranscriptError, Turn, failure_reason
from ai_journey_eval.journey import WITH_SKILL, WITHOUT_SKILL, AnswerOnly, Check, Task, TaskSet
from ai_journey_eval.rescore import rescore_trial
from ai_journey_eval.sandbox import (
    ExpectedSession, IsolationError, Sandbox, require_expected_session, require_maskable,
    require_private_environment, visible_leaks)

SKILL = 'demo-skill'
OPERATING = ExpectedSession(SKILL, False, frozenset(), frozenset({'ops'}))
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
    require_expected_session(SessionInventory((), ('ops',)), OPERATING)


def test_a_session_without_its_planned_server_is_refused():
    with pytest.raises(IsolationError, match='ops'):
        require_expected_session(SessionInventory((), ()), OPERATING)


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


def used_tool(tool_input, *, refused=False):
    return [{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'c', 'input': tool_input}]}},
            {'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 'c', 'content': 'x', 'is_error': refused}]}}]


@pytest.mark.parametrize('tool_input,refused,opened', [
    ({'skill': SKILL}, False, True), ({'file_path': f'.claude/skills/{SKILL}/SKILL.md'}, False, True),
    ({'uri': f'skill://{SKILL}/SKILL.md'}, False, False), ({'file_path': f'{SKILL}/SKILL.md'}, True, False),
    ({'query': f'select:mcp__{SKILL}__look'}, False, False)])
def test_only_a_skill_that_was_loaded_counts_as_opened(tool_input, refused, opened):
    finished = {'type': 'result', 'session_id': 's', 'result': 'Answer.'}
    assert ClaudeCli().read_turn(lines(*used_tool(tool_input, refused=refused), finished), SKILL).skill_opened is opened


def test_claude_transcript():
    started = {'type': 'system', 'subtype': 'init', 'skills': [SKILL], 'mcp_servers': [{'name': 'x'}]}
    finished = {'type': 'result', 'session_id': 's', 'result': 'Answer.', 'total_cost_usd': 0.1}
    output = lines(started, *used_tool({'skill': SKILL}), finished)
    assert ClaudeCli().read_inventory([output]) == SessionInventory((SKILL,), ('x',))
    turn = ClaudeCli().read_turn(output, SKILL)
    assert (turn.session, turn.answer, turn.skill_opened, turn.tool_calls) == ('s', 'Answer.', True, 1)
    for broken in ('', 'not json', lines(started), lines(finished | {'is_error': True})):
        with pytest.raises(TranscriptError):
            ClaudeCli().read_turn(broken, SKILL)


def test_a_cli_that_gave_up_is_quoted():
    assert failure_reason(lines({'type': 'result', 'is_error': True, 'result': 'Overloaded.'})) == 'Overloaded.'
    assert failure_reason(lines({'type': 'error', 'message': 'Limit reached.'}, {'type': 'x'})) == 'Limit reached.'
    assert failure_reason('plain text') == 'plain text'


def test_codex_transcript():
    def item(**fields):
        return {'type': 'item.completed', 'item': fields}
    started, done = {'type': 'thread.started', 'thread_id': 't'}, {'type': 'turn.completed', 'usage': {}}
    read = item(type='command_execution', command=f'cat {SKILL}/SKILL.md', aggregated_output='ok', exit_code=0)
    answer = item(type='agent_message', text='Answer.')
    turn = CodexCli().read_turn(lines(started, read, answer, done), SKILL)
    assert (turn.session, turn.answer, turn.skill_opened, turn.tool_calls) == ('t', 'Answer.', True, 1)
    assert not CodexCli().read_turn(lines(started, read | {'item': read['item'] | {'exit_code': 1}}, answer, done),
                                    SKILL).skill_opened
    blocked = item(type='command_execution', command='ls', aggregated_output='bwrap: loopback: Failed RTM_NEWADDR')
    for broken in (lines(started, answer), lines(started, done), lines(started, blocked, answer, done)):
        with pytest.raises(TranscriptError):
            CodexCli().read_turn(broken, SKILL)


def test_codex_trials_run_without_web_search():
    settings = CodexCli().turn_arguments(None, {})
    assert ('-c', 'web_search="disabled"') in zip(settings, settings[1:])
    searched = {'type': 'item.completed', 'item': {'type': 'web_search', 'query': 'map server settings'}}
    answer = {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Answer.'}}
    transcript = lines({'type': 'thread.started', 'thread_id': 't'}, searched, answer, {'type': 'turn.completed'})
    with pytest.raises(TranscriptError, match='searched the web'):
        CodexCli().read_turn(transcript, SKILL)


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

    def __init__(self, world=AnswerOnly()):
        self.opened = world

    @contextmanager
    def world(self, task, workspace, evidence):
        yield self.opened

    def score(self, task, answer, observed):
        return [Check('answer', answer == 'right', 'That is wrong.')]


class ApprovingWorld(AnswerOnly):
    """A customer who approves what the first reply asked for, and a server that then shows the change."""
    approved = False

    def respond(self, answer):
        if self.approved:
            return None
        self.approved = True
        return 'I approved it.'

    def observe(self):
        return {'approved': self.approved}


class ScriptedAgent:
    name, credential_kind, skill_directory = 'scripted', 'claude-cli', '.claude/skills'

    def installation(self):
        return Path('/'), 'agent'

    def turn_arguments(self, session, servers):
        return ['turn']

    def inventory_commands(self, servers):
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

    def run(arm, answers, part=ScriptedPart()):
        remaining = iter(answers)

        def execute(session, arguments, prompt):
            staged = session.workspace / '.claude/skills' / SKILL / 'SKILL.md'
            return json.dumps({'answer': next(remaining), 'skills': [SKILL] if staged.is_file() else []})
        monkeypatch.setattr(campaigns.TrialSession, 'execute', execute)
        task_set = TaskSet(SKILL, (Task('task', 'Do it. Now.', {'answer': 'right'}),))
        planned, = campaigns.plan_trials(task_set, [('scripted', arm)], range(1, 2))
        setup = campaigns.Campaign(part, task_set, skill, (), tmp_path / 'out')
        return campaigns.Trial(setup, planned).run()
    return run


def test_right_first_answer_succeeds_with_the_opening_sentences_only(run_trial):
    record = run_trial(WITH_SKILL, ['right'])
    assert (record['status'], record['success'], record['sentencesToDone']) == ('scored', True, 2)
    assert record['inventory']['skills'] == [SKILL]


def test_corrections_cost_sentences_and_are_not_success(run_trial):
    record = run_trial(WITHOUT_SKILL, ['wrong', 'right'])
    assert (record['success'], record['sentencesToDone']) == (False, 3)


def test_success_is_judged_after_the_customer_has_decided(run_trial):
    record = run_trial(WITHOUT_SKILL, ['please approve', 'right'], ScriptedPart(ApprovingWorld()))
    assert (record['success'], record['sentencesToDone']) == (True, 3)
    assert [(turn['judged'], turn['observed']) for turn in record['turns']] == [(False, {}), (True, {'approved': True})]


def test_never_right_is_scored_without_a_sentence_count(run_trial):
    record = run_trial(WITHOUT_SKILL, ['wrong'] * 3)
    assert (record['status'], record['success'], record['sentencesToDone']) == ('scored', False, None)


def test_agent_crash_is_recorded_as_crashed(run_trial):
    record = run_trial(WITHOUT_SKILL, [])
    assert (record['status'], record['success'], record['sentencesToDone']) == ('crashed', False, None)


def test_agent_timeout_is_scored_as_failure_not_retried(tmp_path, monkeypatch):
    import subprocess

    def timed_out(session, arguments, prompt):
        raise subprocess.TimeoutExpired(arguments, timeout=1)

    skill = tmp_path / 'skill'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: demo-skill\n---\n')
    monkeypatch.setitem(campaigns.AGENTS, 'scripted', ScriptedAgent())
    monkeypatch.setattr(campaigns, 'cli_environment',
                        lambda home, kind: {'HOME': str(home), 'CLAUDE_CODE_OAUTH_TOKEN': TOKEN})
    monkeypatch.setattr(campaigns, 'probe', lambda sandbox, hidden: None)
    monkeypatch.setattr(campaigns.TrialSession, 'execute', timed_out)
    task_set = TaskSet(SKILL, (Task('task', 'Do it. Now.', {'answer': 'right'}),))
    planned, = campaigns.plan_trials(task_set, [('scripted', WITHOUT_SKILL)], range(1, 2))
    setup = campaigns.Campaign(ScriptedPart(), task_set, skill, (), tmp_path / 'out')
    record = campaigns.Trial(setup, planned).run()
    assert (record['status'], record['success'], record['sentencesToDone']) == ('scored', False, None)
    assert record['timedOut'] is True


def test_probe_timeout_remains_crashed_not_scored(run_trial, monkeypatch):
    import subprocess

    def probe_timeout(sandbox, hidden):
        raise subprocess.TimeoutExpired(['probe'], timeout=1)

    monkeypatch.setattr(campaigns, 'probe', probe_timeout)
    record = run_trial(WITHOUT_SKILL, ['right'])
    assert record['status'] == 'crashed'
    assert not record.get('timedOut')


def test_rescore_preserves_timed_out_trials():
    empty = {'task': 'task', 'status': 'scored', 'timedOut': True, 'success': False,
             'sentencesToDone': None, 'turns': []}
    after_turn = empty | {'turns': [{'message': 'Do it.', 'answer': 'close', 'judged': True}]}
    assert rescore_trial(empty, {}, ScriptedPart()) == empty
    assert rescore_trial(after_turn, {}, ScriptedPart()) == after_turn


def test_isolation_is_checked_on_every_turn(run_trial, monkeypatch):
    checked = []
    monkeypatch.setattr(campaigns, 'require_expected_session', lambda inventory, expected: checked.append(expected))
    run_trial(WITHOUT_SKILL, ['wrong', 'right'])
    assert [expected.treatment_present for expected in checked] == [False, False]


def test_rescoring_keeps_only_conversations_the_new_scoring_would_have_had(run_trial):
    record, task = run_trial(WITHOUT_SKILL, ['close', 'right']), Task('task', 'Do it. Now.', {'answer': 'x'})

    class Accepting(ScriptedPart):
        def __init__(self, accepted):
            super().__init__()
            self.accepted = accepted

        def score(self, task, answer, observed):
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
    with pytest.raises(ValueError, match='different task'):
        rescore_trial(record, {'task': Task('task', task.opening, task.expected, {'files': {}})}, Accepting([]))


def test_rescoring_checks_the_correction_before_a_turn_the_customer_answered():
    message = {'message': 'Do it.', 'answer': 'close', 'judged': True, 'passed': False, 'failedChecks': ['answer']}
    asked = {'message': 'An earlier correction.', 'answer': 'waiting', 'judged': False}
    record = {'task': 'task', 'status': 'scored', 'turns': [message, asked]}
    rescored = rescore_trial(record, {'task': Task('task', 'Do it.', {'answer': 'right'})}, ScriptedPart())
    assert rescored['status'] == 'needs-new-run'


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


GIVEN = {'HOME': '/srv/trial/home', 'PATH': '/usr/bin:/bin', 'CODEX_HOME': '/srv/trial/home/.codex'}


@pytest.mark.parametrize('added', [
    {'AWS_REGION': 'us-east-1'}, {'PATH': '/srv/trial/work/bin:/usr/bin:/bin'}, {'PATH': '/bin'},
])
def test_a_world_may_add_variables_and_programs_of_its_own(added):
    require_private_environment(added, GIVEN)


@pytest.mark.parametrize('added', [
    {'HOME': '/srv/trial/work'}, {'CODEX_HOME': '/srv/trial/work'}, {'CLAUDE_CONFIG_DIR': '/srv/trial/work'},
    {'ANTHROPIC_API_KEY': 'key'}, {'LD_PRELOAD': '/srv/trial/work/x.so'}, {'BASH_ENV': '/srv/trial/work/x'},
    {'A=1; export B': 'x'}, {'PATH': '/srv/cli:/usr/bin'}, {'PATH': '/usr/local/share/tools:/usr/bin'},
    {'PATH': '/srv/trial/work/../../../usr/share:/usr/bin'}, {'PATH': '/srv/trial/workshop:/usr/bin'},
    {'PATH': 'bin:/usr/bin'}, {'PATH': '/usr/bin:'},
])
def test_a_world_cannot_reach_out_of_its_trial(added):
    with pytest.raises(IsolationError):
        require_private_environment(added, GIVEN)


def bare_session(trial):
    session = campaigns.TrialSession.__new__(campaigns.TrialSession)
    session.sandbox, session.agent, session.executable = Sandbox(trial, trial), ClaudeCli(), '/srv/cli/claude'
    session.home, session.environment = trial / 'home', dict(GIVEN)
    session.home.mkdir()
    return session


def test_the_workspace_a_world_puts_on_the_path_is_named_as_the_trial_sees_it(tmp_path):
    session = bare_session(tmp_path)
    session.adopt({'PATH': f'{tmp_path}/work/bin:/usr/bin', 'NOTE': "it's $HOME"})
    assert session.environment == GIVEN | {'PATH': '/srv/trial/work/bin:/usr/bin', 'NOTE': "it's $HOME"}
    login_shell = campaigns.subprocess.run(
        ['bash', '-c', f'. {tmp_path}/home/.bash_profile; printf "%s|%s" "$PATH" "$NOTE"'], capture_output=True, text=True)
    assert login_shell.stdout == "/srv/trial/work/bin:/usr/bin|it's $HOME"


def test_a_refused_world_changes_nothing(tmp_path):
    session = bare_session(tmp_path)
    with pytest.raises(IsolationError):
        session.adopt({'AWS_REGION': 'us-east-1', 'PATH': '/usr/share'})
    assert session.environment == GIVEN and not (session.home / '.bash_profile').exists()


def test_a_cli_that_gives_up_is_quoted_before_its_warnings(tmp_path, monkeypatch):
    session = bare_session(tmp_path)
    refusal = lines({'type': 'turn.failed', 'error': {'message': 'The model is not supported.'}})
    ended = type('Ended', (), {'returncode': 1, 'stdout': refusal, 'stderr': 'Warning: -c is deprecated.'})
    monkeypatch.setattr(campaigns.subprocess, 'run', lambda *_, **__: ended)
    with pytest.raises(RuntimeError, match='The model is not supported'):
        session.execute([], '')
    ended.stdout = ''
    with pytest.raises(RuntimeError, match='deprecated'):
        session.execute([], '')
