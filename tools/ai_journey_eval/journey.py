"""Task-set format and the contract each part of the AI journey implements."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
import re
from typing import Protocol

import yaml

WITHOUT_SKILL = 'without-skill'
WITH_SKILL = 'with-skill'
ARMS = (WITHOUT_SKILL, WITH_SKILL)
TASK_SET_SCHEMA = 'honua.ai-journey-task-set/v1'
REQUIRED_KEYS = frozenset({'id', 'opening', 'expected'})
OPTIONAL_KEYS = frozenset({'setup', 'held_out', 'blocked_by', 'taught'})
_TASK_ID = re.compile(r'[a-z][a-z0-9-]{2,60}')
_DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
SELECTION_KEYS = frozenset({'ran', 'runsPerTask', 'trialDigestsSha256', 'takenOut'})
_ISSUE = re.compile(r'[\w.-]+#\d+')
_SENTENCE_END = re.compile(r'[.!?]+(?=\s|$)')


class TaskSetError(ValueError):
    """The task set cannot be scored as written."""


@dataclass(frozen=True)
class Check:
    """One scored fact. `correction` is what a customer would say on seeing it fail."""
    name: str
    passed: bool
    correction: str


@dataclass(frozen=True)
class Task:
    """`taught`: written to match what the skill teaches, so it cannot prove a gain."""
    id: str
    opening: str
    expected: dict
    setup: dict = field(default_factory=dict)
    held_out: bool = False
    blocked_by: str | None = None
    taught: bool = False


@dataclass(frozen=True)
class TaskSet:
    """`blocked` maps a task that a filed server fault makes impossible to that issue; it runs in no arm.
    `chosen_for_failures`: its tasks were kept because agents without the skill failed them, so only held-out tasks, which
    nobody chose that way, can prove a gain. `selection` says when that was done and with which runs. `limits` are sentences
    the report has to carry."""
    skill: str
    tasks: tuple[Task, ...]
    blocked: Mapping[str, str] = field(default_factory=dict)
    situations: Path | None = None
    changed_after_results: tuple[str, ...] = ()
    chosen_for_failures: bool = False
    limits: tuple[str, ...] = ()
    selection: Mapping[str, object] | None = None


class World(Protocol):
    """What one trial's agent acts on, and the simulated customer's side of it.

    A world may also have `environment`: variables for the agent's session. It can add variables and put directories of
    the trial's workspace on PATH, and cannot change anything else the session was given.
    """
    mcp_servers: Mapping[str, str]
    secrets: set[str]

    def respond(self, answer: str) -> str | None:
        """What the customer does and says before judging the answer, such as deciding on a requested approval."""

    def observe(self) -> dict:
        """The resulting state as JSON, read from the world and never from the agent."""


class AnswerOnly:
    """A world the agent cannot change: only its answer counts."""
    mcp_servers: Mapping[str, str] = {}
    secrets: set[str] = set()

    def respond(self, answer: str) -> str | None:
        return None

    def observe(self) -> dict:
        return {}


@contextmanager
def answer_only_world() -> Iterator[World]:
    yield AnswerOnly()


class JourneyPart(Protocol):
    """What Part 1, 2 or 4 supplies; the campaign, isolation and pass rule are shared."""
    answer_contract: str

    def identity(self) -> dict[str, str]:
        """Inputs two campaigns must share to be comparable."""

    def scorer_files(self) -> tuple[Path, ...]: ...

    def world(self, task: Task, workspace: Path, evidence: Path) -> AbstractContextManager[World]:
        """Prepare the workspace and whatever the agent acts on; `evidence` receives records the agent cannot see."""

    def score(self, task: Task, answer: str, observed: dict) -> list[Check]: ...

    def validate(self, task: Task) -> None: ...


def count_sentences(text: str) -> int:
    """Sentences a person typed; a closing fragment without punctuation counts as one."""
    ends = [match.end() for match in _SENTENCE_END.finditer(text)]
    trailing = text[ends[-1]:] if ends else text
    return len(ends) + bool(trailing.strip())


def _task(entry: dict) -> Task:
    if not isinstance(entry, dict) or not REQUIRED_KEYS <= set(entry) <= REQUIRED_KEYS | OPTIONAL_KEYS:
        raise TaskSetError('each task needs id, opening and expected, and may have setup and held_out')
    if not isinstance(entry['id'], str) or not _TASK_ID.fullmatch(entry['id']):
        raise TaskSetError(f'invalid task id: {entry["id"]!r}')
    if not isinstance(entry['opening'], str) or not entry['opening'].strip():
        raise TaskSetError(f'{entry["id"]}: the opening is empty')
    if not isinstance(entry['expected'], dict) or not entry['expected']:
        raise TaskSetError(f'{entry["id"]}: a task without expectations cannot fail')
    if not isinstance(entry.get('held_out', False), bool):
        raise TaskSetError(f'{entry["id"]}: held_out is true or false')
    if not isinstance(entry.get('taught', False), bool):
        raise TaskSetError(f'{entry["id"]}: taught is true or false')
    if 'blocked_by' in entry and not _ISSUE.fullmatch(str(entry['blocked_by'])):
        raise TaskSetError(f'{entry["id"]}: blocked_by names the issue, such as honua-server#12957')
    return Task(entry['id'], ' '.join(entry['opening'].split()), entry['expected'], entry.get('setup', {}),
                entry.get('held_out', False), entry.get('blocked_by'), entry.get('taught', False))


def _selection(recorded: object) -> dict | None:
    if recorded is None:
        return None
    if not isinstance(recorded, dict) or set(recorded) != SELECTION_KEYS:
        raise TaskSetError(f'selection needs exactly {", ".join(sorted(SELECTION_KEYS))}')
    if not _DIGEST.fullmatch(str(recorded['trialDigestsSha256'])) or not isinstance(recorded['takenOut'], list):
        raise TaskSetError('selection: trialDigestsSha256 comes from the report of those runs, and takenOut is a list of task ids')
    return recorded | {'ran': str(recorded['ran'])}


def load_task_set(path: Path) -> TaskSet:
    """The tasks a campaign can run."""
    everything = load_with_blocked_tasks(path)
    return replace(everything, tasks=tuple(task for task in everything.tasks if not task.blocked_by))


def load_with_blocked_tasks(path: Path) -> TaskSet:
    document = yaml.safe_load(path.read_text(encoding='utf-8'))
    if not isinstance(document, dict) or document.get('schema') != TASK_SET_SCHEMA:
        raise TaskSetError(f'expected schema {TASK_SET_SCHEMA}')
    tasks = tuple(_task(entry) for entry in document.get('tasks') or ())
    if not tasks:
        raise TaskSetError('the task set is empty')
    if len({task.id for task in tasks}) != len(tasks):
        raise TaskSetError('task ids must be unique')
    if not isinstance(document.get('skill'), str) or not document['skill']:
        raise TaskSetError('the task set must name its skill')
    if not isinstance(document.get('chosen_for_failures', False), bool):
        raise TaskSetError('chosen_for_failures is true or false')
    situations = document.get('situations')
    return TaskSet(document['skill'], tasks, {task.id: task.blocked_by for task in tasks if task.blocked_by},
                   path.parent / situations if situations else None, tuple(document.get('changed_after_results', ())),
                   document.get('chosen_for_failures', False), tuple(document.get('limits', ())),
                   _selection(document.get('selection')))
