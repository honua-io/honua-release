"""Subscription CLI adapters: how to start, continue and read a session."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import shutil
from typing import Protocol

from ai_journey_eval.sandbox import CLI_MOUNT, SessionInventory

SOL_MODEL, OPUS_MODEL = 'gpt-6.1-sol', 'claude-opus-5-6'
CLAUDE_TOOLS = ('Bash', 'Read', 'Glob', 'Grep', 'Skill')
CLAUDE_MCP_TOOLS = ('ToolSearch', 'ListMcpResourcesTool', 'ReadMcpResourceTool')
CODEX_SETTINGS = ('approval_policy="never"', 'forced_login_method="chatgpt"', 'skills.bundled.enabled=false',
                  'features.apps=false', 'features.plugins=false', 'web_search="disabled"')
_CODEX_SKILL = re.compile(r'^- ([\w-]+): .*\(file: [^)]*SKILL\.md\)$', re.M)
_SANDBOX_STARTUP_FAILURE = re.compile(r'bwrap: .*(Failed|No permissions|Operation not permitted)', re.I)


class TranscriptError(RuntimeError):
    """The CLI did not complete a turn that can be scored."""


@dataclass(frozen=True)
class Turn:
    session: str
    answer: str
    skill_opened: bool
    tool_calls: int
    usage: dict = field(default_factory=dict)
    list_price_usd: float | None = None


class AgentCli(Protocol):
    name: str
    credential_kind: str
    model: str
    skill_directory: str

    def installation(self) -> tuple[Path, str]: ...

    def turn_arguments(self, session: str | None, mcp_servers: Mapping[str, str]) -> list[str]: ...

    def inventory_commands(self, mcp_servers: Mapping[str, str]) -> list[list[str]]: ...

    def read_inventory(self, reports: list[str]) -> SessionInventory: ...

    def read_turn(self, output: str, skill: str) -> Turn: ...


def _executable(command: str) -> Path:
    located = shutil.which(command)
    if located is None:
        raise FileNotFoundError(f'{command} is not installed')
    return Path(located).resolve()


def _events(output: str) -> list[dict]:
    try:
        return [json.loads(line) for line in output.splitlines() if line.strip()]
    except ValueError:
        raise TranscriptError('the CLI wrote output that is not JSON lines') from None


def failure_reason(output: str, errors: str = '') -> str:
    """What a CLI that gave up says about it: its last event that carries a reason, before any warning in `errors`."""
    try:
        reasons = [event.get('result') or event.get('message') or event.get('error') for event in _events(output)
                   if event.get('is_error') or event.get('type') in ('error', 'turn.failed')]
    except TranscriptError:
        reasons = []
    return str(reasons[-1])[:500] if reasons else (errors.strip() or output.strip())[-500:]


def _names_skill(skill: str, tool_input: str) -> bool:
    """By the skill tool or by reading one of its files; an MCP server may have the skill's name. The gateway never serves
    the server's own copy, and the CLI reports that refusal as a plain result."""
    return f'"skill": "{skill}"' in tool_input or f'{skill}/' in tool_input.replace(f'skill://{skill}/', '')


def _content_blocks(events: list[dict], role: str, kind: str) -> list[dict]:
    return [block for event in events if event.get('type') == role and isinstance(event['message']['content'], list)
            for block in event['message']['content'] if block.get('type') == kind]


class ClaudeCli:
    name = 'opus'
    credential_kind = 'claude-cli'
    model = OPUS_MODEL
    skill_directory = '.claude/skills'

    def installation(self) -> tuple[Path, str]:
        binary = _executable('claude')
        return binary.parent, str(CLI_MOUNT / binary.name)

    def turn_arguments(self, session: str | None, mcp_servers: Mapping[str, str]) -> list[str]:
        built_in = ','.join((*CLAUDE_TOOLS, *(CLAUDE_MCP_TOOLS if mcp_servers else ())))
        allowed = ','.join((built_in, *(f'mcp__{name}' for name in mcp_servers)))
        configuration = {'mcpServers': {name: {'type': 'http', 'url': url} for name, url in mcp_servers.items()}}
        return ['-p', '--model', self.model, '--output-format', 'stream-json', '--verbose',
                '--setting-sources', 'project', '--strict-mcp-config', '--mcp-config', json.dumps(configuration),
                '--no-chrome', '--tools', built_in, '--allowedTools', allowed, '--permission-mode', 'dontAsk',
                *(['--resume', session] if session else [])]

    def inventory_commands(self, mcp_servers: Mapping[str, str]) -> list[list[str]]:
        """None: each turn's own `init` event is its inventory."""
        return []

    def read_inventory(self, reports: list[str]) -> SessionInventory:
        started = [event for event in _events(reports[0]) if event.get('subtype') == 'init']
        if not started:
            raise TranscriptError('Claude Code reported no session start')
        return SessionInventory(tuple(started[0]['skills']),
                                tuple(server['name'] for server in started[0]['mcp_servers']
                                      if server.get('status', 'connected') == 'connected'))

    def read_turn(self, output: str, skill: str) -> Turn:
        events = _events(output)
        results = [event for event in events if event.get('type') == 'result']
        if not results or results[-1].get('is_error') or not isinstance(results[-1].get('result'), str):
            raise TranscriptError('Claude Code did not finish the turn')
        calls = _content_blocks(events, 'assistant', 'tool_use')
        succeeded = {result['tool_use_id'] for result in _content_blocks(events, 'user', 'tool_result')
                     if not result.get('is_error')}
        return Turn(results[-1]['session_id'], results[-1]['result'],
                    any(call['id'] in succeeded and _names_skill(skill, json.dumps(call['input'])) for call in calls),
                    len(calls),
                    results[-1].get('usage', {}), results[-1].get('total_cost_usd'))


class CodexCli:
    name = 'sol'
    credential_kind = 'codex-cli'
    model = SOL_MODEL
    skill_directory = '.agents/skills'

    def installation(self) -> tuple[Path, str]:
        binary = _executable('codex')
        return binary.parents[1], str(CLI_MOUNT / binary.parent.name / binary.name)

    def _settings(self, mcp_servers: Mapping[str, str]) -> list[str]:
        servers = [setting for name, url in mcp_servers.items() for setting in (
            f'mcp_servers.{name}.url={json.dumps(url)}', f'mcp_servers.{name}.default_tools_approval_mode="approve"')]
        return [argument for setting in (*CODEX_SETTINGS, *servers) for argument in ('-c', setting)]

    def turn_arguments(self, session: str | None, mcp_servers: Mapping[str, str]) -> list[str]:
        # The harness namespace is the sandbox; Codex cannot nest its own inside it.
        return ['exec', *self._settings(mcp_servers), '-m', self.model, '-s', 'danger-full-access', '--color', 'never',
                *(['resume', session] if session else []), '--json', '--skip-git-repo-check',
                '--ignore-user-config', '--ignore-rules', '-']

    def inventory_commands(self, mcp_servers: Mapping[str, str]) -> list[list[str]]:
        settings = self._settings(mcp_servers)
        return [['debug', 'prompt-input', *settings, 'inventory'], ['mcp', 'list', '--json', *settings]]

    def read_inventory(self, reports: list[str]) -> SessionInventory:
        try:
            prompt, servers = map(json.loads, reports)
        except ValueError:
            raise TranscriptError('Codex did not report its prompt input and MCP servers') from None
        texts = [part['text'] for item in prompt if item.get('type') == 'message'
                 for part in item['content'] if part.get('type') == 'input_text']
        if not texts:
            raise TranscriptError('Codex rendered an empty prompt input')
        return SessionInventory(tuple(name for text in texts for name in _CODEX_SKILL.findall(text)),
                                tuple(server['name'] for server in servers))

    def read_turn(self, output: str, skill: str) -> Turn:
        events = _events(output)
        items = [event['item'] for event in events if event.get('type') == 'item.completed']
        answers = [item['text'] for item in items if item.get('type') == 'agent_message']
        completed = [event for event in events if event.get('type') == 'turn.completed']
        if not completed or not answers:
            raise TranscriptError('Codex did not finish the turn')
        if any(item.get('type') == 'web_search' for item in items):
            raise TranscriptError('Codex searched the web, which the trial does not allow')
        commands = [item for item in items if item.get('type') == 'command_execution']
        if any(_SANDBOX_STARTUP_FAILURE.search(item.get('aggregated_output') or '') for item in commands):
            raise TranscriptError('the Codex command sandbox did not start')
        session = next(event['thread_id'] for event in events if event.get('type') == 'thread.started')
        opened = any(item.get('exit_code') == 0 and _names_skill(skill, item['command']) for item in commands)
        return Turn(session, answers[-1], opened,
                    len(commands) + sum(item.get('type') == 'mcp_tool_call' for item in items),
                    completed[-1].get('usage', {}))


AGENTS: dict[str, AgentCli] = {agent.name: agent for agent in (ClaudeCli(), CodexCli())}
