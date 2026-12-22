"""Task-set format and the contract each part of the AI journey implements."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Protocol

import yaml

WITHOUT_SKILL = 'without-skill'
WITH_SKILL = 'with-skill'
ARMS = (WITHOUT_SKILL, WITH_SKILL)
TASK_SET_SCHEMA = 'honua.ai-journey-task-set/v1'
_TASK_ID = re.compile(r'[a-z][a-z0-9-]{2,60}')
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
    id: str
    opening: str
    expected: dict


@dataclass(frozen=True)
class TaskSet:
    skill: str
    tasks: tuple[Task, ...]


class JourneyPart(Protocol):
    """What Part 1, 2 or 4 supplies; the campaign, isolation and pass rule are shared."""
    answer_contract: str

    def prepare_workspace(self, workspace: Path) -> None: ...

    def score(self, task: Task, answer: str) -> list[Check]: ...

    def validate(self, task: Task) -> None: ...


def count_sentences(text: str) -> int:
    """Sentences a person typed; a closing fragment without punctuation counts as one."""
    ends = [match.end() for match in _SENTENCE_END.finditer(text)]
    trailing = text[ends[-1]:] if ends else text
    return len(ends) + bool(trailing.strip())


def _task(entry: dict) -> Task:
    if not isinstance(entry, dict) or set(entry) != {'id', 'opening', 'expected'}:
        raise TaskSetError('each task needs exactly id, opening and expected')
    if not isinstance(entry['id'], str) or not _TASK_ID.fullmatch(entry['id']):
        raise TaskSetError(f'invalid task id: {entry["id"]!r}')
    if not isinstance(entry['opening'], str) or not entry['opening'].strip():
        raise TaskSetError(f'{entry["id"]}: the opening is empty')
    if not isinstance(entry['expected'], dict) or not entry['expected']:
        raise TaskSetError(f'{entry["id"]}: a task without expectations cannot fail')
    return Task(entry['id'], ' '.join(entry['opening'].split()), entry['expected'])


def load_task_set(path: Path) -> TaskSet:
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
    return TaskSet(document['skill'], tasks)
