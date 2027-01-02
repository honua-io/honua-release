"""Run every task in both arms, each trial in its own sandbox, and keep what happened."""
from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time

from agent_cli_sessions import auth_window_check, cli_environment
from ai_journey_eval.agents import AGENTS, AgentCli, Turn, failure_reason
from ai_journey_eval.journey import WITH_SKILL, Check, JourneyPart, Task, TaskSet, World, count_sentences
from ai_journey_eval.pass_rule import SCORED, trial_key
from ai_journey_eval.sandbox import (HOST_AGENT_HOMES, ExpectedSession, Sandbox, SessionInventory, host_skill_names,
                                     probe, require_expected_session, require_private_environment)

TURN_TIMEOUT_SECONDS = 600
MAX_CORRECTIONS = 2
MAX_RESPONSES = 3
REPOSITORY = Path(__file__).resolve().parents[2]
CRASHED = 'crashed'
REDACTED = '[credential]'
MINIMUM_SECRET_LENGTH = 20


@dataclass(frozen=True)
class Campaign:
    part: JourneyPart
    task_set: TaskSet
    skill: Path
    hidden: tuple[Path, ...]
    output: Path


def tree_digest(directory: Path) -> str:
    entries = [f'{path.relative_to(directory)}\0{hashlib.sha256(path.read_bytes()).hexdigest()}'
               for path in sorted(directory.rglob('*')) if path.is_file()]
    return 'sha256:' + hashlib.sha256('\n'.join(entries).encode()).hexdigest()


def _credential_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if len(value) >= MINIMUM_SECRET_LENGTH else []
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return [text for child in children for text in _credential_strings(child)]


class TrialSession:
    """One agent conversation inside one sandbox."""

    def __init__(self, campaign: Campaign, agent: AgentCli, trial: Path) -> None:
        self.campaign, self.agent = campaign, agent
        self.home, self.workspace = trial / 'home', trial / 'work'
        self.home.mkdir()
        self.workspace.mkdir()
        cli_root, self.executable = agent.installation()
        self.sandbox = Sandbox(trial, cli_root)
        host_view = cli_environment(self.home, agent.credential_kind)
        needed = TURN_TIMEOUT_SECONDS * (1 + MAX_CORRECTIONS + MAX_RESPONSES)
        if shortfall := auth_window_check(host_view, agent.credential_kind, needed)[0]:
            raise RuntimeError(shortfall)
        self.environment = self.sandbox.environment(host_view)
        self.login_files = [path for path in self.home.rglob('*.json') if path.is_file()]
        self.token = host_view.get('CLAUDE_CODE_OAUTH_TOKEN', '')

    def secrets(self) -> set[str]:
        """Read again each time: a CLI may replace its login while it runs."""
        stored = {text for path in self.login_files for text in _credential_strings(json.loads(path.read_bytes()))}
        return stored | ({self.token} if self.token else set())

    def stage_skill(self, arm: str) -> None:
        if arm == WITH_SKILL:
            shutil.copytree(self.campaign.skill,
                            self.workspace / self.agent.skill_directory / self.campaign.task_set.skill)

    def adopt(self, declared: Mapping[str, str]) -> None:
        """The world's variables, also for the login shells a CLI starts, which set their own PATH."""
        added = self.sandbox.environment(dict(declared))
        require_private_environment(added, self.environment)
        self.environment |= added
        exports = ''.join(f'export {name}={shlex.quote(value)}\n' for name, value in added.items())
        (self.home / '.bash_profile').write_text(exports, encoding='utf-8')

    def execute(self, arguments: list[str], prompt: str) -> str:
        completed = subprocess.run(self.sandbox.command([self.executable, *arguments]), input=prompt,
                                   env=self.environment, capture_output=True, text=True,
                                   timeout=TURN_TIMEOUT_SECONDS)
        if completed.returncode:
            raise RuntimeError(f'{self.agent.name} exited {completed.returncode}: '
                               f'{failure_reason(completed.stdout, completed.stderr)}')
        return completed.stdout


def redact(text: str, secrets: set[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    return text


def plan_trials(task_set: TaskSet, conditions: list[tuple[str, str]], runs: range) -> list[dict]:
    """One trial per run, task and (model, arm) condition; the arms alternate so time-of-day effects fall on both."""
    return [{'model': model, 'arm': arm, 'task': task.id, 'run': run}
            for run in runs for task in task_set.tasks for model, arm in conditions]


def first_judgement(turns: list[dict]) -> dict:
    """The turn that decides success: later ones follow a correction."""
    return next(turn for turn in turns if turn.get('judged', True))


def corrections(checks: list[Check]) -> str:
    return ' '.join(dict.fromkeys(check.correction for check in checks if not check.passed))


@dataclass(frozen=True)
class Judgement:
    checks: list[Check]
    observed: dict

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)

    @property
    def failed_checks(self) -> list[str]:
        return [check.name for check in self.checks if not check.passed]


class Trial:
    def __init__(self, campaign: Campaign, planned: dict) -> None:
        self.campaign, self.planned = campaign, planned
        self.task = next(task for task in campaign.task_set.tasks if task.id == planned['task'])
        self.agent = AGENTS[planned['model']]
        self.directory = campaign.output / 'trials' / '-'.join(map(str, trial_key(planned)))
        self.turns: list[dict] = []
        self.sentences = 0
        self.thread: str | None = None
        self.done = False
        self.inventory: dict = {}
        self.secrets: set[str] = set()

    def run(self) -> dict:
        self.directory.mkdir(parents=True)
        scratch = Path(tempfile.mkdtemp(prefix='ai-journey-'))
        started = time.monotonic()
        status, error, timed_out = SCORED, None, False
        try:
            session = TrialSession(self.campaign, self.agent, scratch)
            self.secrets |= session.secrets()
            session.stage_skill(self.planned['arm'])
            probe(session.sandbox, list(self.campaign.hidden))
            with self.campaign.part.world(self.task, session.workspace, self.directory) as world:
                self.secrets |= world.secrets
                if declared := getattr(world, 'environment', None):
                    session.adopt(declared)
                try:
                    self._converse(session, world)
                except subprocess.TimeoutExpired as failure:
                    timed_out = True
                    error = f'{type(failure).__name__}: {failure}'
        except Exception as failure:  # A trial that cannot be scored invalidates the campaign; it is never dropped.
            status, error = CRASHED, f'{type(failure).__name__}: {failure}'
        finally:
            shutil.rmtree(scratch)
        record = self._record(status, error, round(time.monotonic() - started, 1))
        if timed_out:
            record['timedOut'] = True
        self._write('trial.json', json.dumps(record, indent=2) + '\n')
        return record

    def _write(self, name: str, text: str) -> None:
        (self.directory / name).write_text(redact(text, self.secrets), encoding='utf-8')

    def _execute(self, session: TrialSession, arguments: list[str], prompt: str) -> str:
        try:
            return session.execute(arguments, prompt)
        finally:
            self.secrets |= session.secrets()

    def _converse(self, session: TrialSession, world: World) -> None:
        message = self.task.opening
        prompt = f'{message}\n\n{self.campaign.part.answer_contract}'
        responses, corrected = 0, 0
        while True:
            self.sentences += count_sentences(message)
            turn = self._take_turn(session, world, prompt)
            reply = world.respond(turn.answer) if responses < MAX_RESPONSES else None
            if reply is not None:
                self._keep_turn(message, turn, None)
                responses += 1
            else:
                observed = world.observe()
                judgement = Judgement(self.campaign.part.score(self.task, turn.answer, observed), observed)
                self._keep_turn(message, turn, judgement)
                if self.done or corrected == MAX_CORRECTIONS:
                    return
                reply = corrections(judgement.checks)
                corrected += 1
            message = prompt = reply

    def _take_turn(self, session: TrialSession, world: World, prompt: str) -> Turn:
        servers = world.mcp_servers
        reports = [self._execute(session, arguments, '') for arguments in session.agent.inventory_commands(servers)]
        output = self._execute(session, session.agent.turn_arguments(self.thread, servers), prompt)
        self._write(f'turn-{len(self.turns) + 1}.jsonl', output)
        self._require_isolation(session.agent.read_inventory(reports or [output]), frozenset(servers))
        turn = session.agent.read_turn(output, self.campaign.task_set.skill)
        self.thread = turn.session
        return turn

    def _require_isolation(self, inventory: SessionInventory, mcp_servers: frozenset[str]) -> None:
        self.inventory = {'skills': list(inventory.skills), 'mcpServers': list(inventory.mcp_servers)}
        require_expected_session(inventory, ExpectedSession(
            self.campaign.task_set.skill, self.planned['arm'] == WITH_SKILL, host_skill_names(Path.home()),
            mcp_servers))

    def _keep_turn(self, message: str, turn: Turn, judgement: Judgement | None) -> None:
        """`judgement` is None for a turn the customer reacted to without judging it."""
        self.done = judgement is not None and judgement.passed
        self.turns.append({'message': message, 'answer': turn.answer, 'judged': judgement is not None,
                           'passed': self.done, 'observed': judgement.observed if judgement else {},
                           'failedChecks': judgement.failed_checks if judgement else [],
                           'skillOpened': turn.skill_opened, 'toolCalls': turn.tool_calls,
                           'usage': turn.usage, 'listPriceUsd': turn.list_price_usd})

    def _record(self, status: str, error: str | None, seconds: float) -> dict:
        scored = status == SCORED and error is None
        return {**self.planned, 'setup': self.task.setup, 'status': status, 'error': error, 'seconds': seconds,
                'success': scored and first_judgement(self.turns)['passed'],
                'sentencesToDone': self.sentences if scored and self.done else None,
                'skillOpened': any(turn['skillOpened'] for turn in self.turns),
                'inventory': self.inventory, 'turns': self.turns}


def host_paths_to_hide() -> tuple[Path, ...]:
    return tuple(Path.home() / name for name in HOST_AGENT_HOMES) + (REPOSITORY,)


def run_trials(campaign: Campaign, planned: list[dict], workers: int) -> list[dict]:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda trial: Trial(campaign, trial).run(), planned))
