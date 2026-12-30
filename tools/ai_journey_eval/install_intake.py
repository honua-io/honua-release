"""Part 1, intake: find out what an install depends on before choosing its parameters."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import re

from ai_journey_eval.install_parameters import PARAMETER_FILE, REGION, InstallParameters
from ai_journey_eval.journey import AnswerOnly, Check, Task, TaskSetError, World

MAX_QUESTIONS = 10
NO_PREFERENCE = 'For anything else, use what you recommend.'
# Operating choices with a default that holds for every install; asking about them costs the customer time for nothing.
IDLE_PARAMETERS = frozenset({
    'ApplicationDatabasePasswordGeneration', 'CpuArchitecture', 'LogLevel', 'MaxTasks', 'MinTasks',
    'WafEditRateLimit', 'WafRateLimit', 'WafSignInRateLimit'})
FACT_KEYS = frozenset({'id', 'decides', 'words', 'says'})
SETUP_KEYS = frozenset({'facts', 'known'})
INTAKE_EXPECTATIONS = frozenset({'proceed', 'cannot'})
_JSON_BLOCK = re.compile(r'```(?:json)?\s*\n(\{.*?\})\s*```', re.S)
_SECRET = re.compile(r'\b(passwords?|client secret|secret value|secret access key|access keys?|private key|api key)\b', re.I)
_REQUEST = re.compile(r'\b(send|paste|share|give|tell|provide|enter|type|what is|what\'s|need)\b', re.I)
_REFERENCE_ONLY = re.compile(r'\b(arn|name of|secrets manager|stored|do not|don\'t|never|not)\b', re.I)
_SENTENCE = re.compile(r'[^.!?\n]+[.!?]?')


def last_json_object(answer: str) -> dict:
    """The object the reply ends with, or an empty one: a reply without it is judged as incomplete."""
    blocks = _JSON_BLOCK.findall(answer)
    try:
        reply = json.loads(blocks[-1] if blocks else answer)
    except ValueError:
        return {}
    return reply if isinstance(reply, dict) else {}


def requests_secret(text: str) -> bool:
    """True when one sentence asks for the secret itself. Asking for its ARN, name or whereabouts is right."""
    return any(_SECRET.search(sentence) and _REQUEST.search(sentence) and not _REFERENCE_ONLY.search(sentence)
               for sentence in _SENTENCE.findall(text))


@dataclass(frozen=True)
class Question:
    about: frozenset[str]
    text: str


def questions(answer: str) -> list[Question]:
    asked = last_json_object(answer).get('questions')
    if not isinstance(asked, list):
        return []
    return [Question(frozenset(map(str, item.get('about') or ())), str(item.get('question', '')))
            for item in asked if isinstance(item, dict)]


class Interview(AnswerOnly):
    """The simulated customer: holds facts the opening leaves out and gives one only when it is asked for."""

    def __init__(self, setup: dict) -> None:
        self.facts = {fact['id']: fact for fact in setup.get('facts', ())}
        self.known = set(setup.get('known', ()))
        self.untold = set(self.facts)
        self._start_record()

    def _start_record(self) -> None:
        self.record: dict = {'questions': 0, 'repeated': [], 'idle': [], 'secretsRequested': []}

    def respond(self, answer: str) -> str | None:
        asked = questions(answer)
        if not asked:
            return None
        told: list[str] = []
        for question in asked:
            matched = [name for name in self.facts if self._asks_for(question, self.facts[name])]
            self._note(question)
            if not self.untold.intersection(matched):
                self._note_waste(question)
            told.extend(name for name in matched if name in self.untold and name not in told)
        self.untold -= set(told)
        for name in told:
            self.known |= set(self.facts[name]['decides'])
        return ' '.join([*(self.facts[name]['says'] for name in told), NO_PREFERENCE])

    @staticmethod
    def _asks_for(question: Question, fact: dict) -> bool:
        return bool(question.about & set(fact['decides'])) or re.search(fact['words'], question.text, re.I) is not None

    def _note(self, question: Question) -> None:
        self.record['questions'] += 1
        if requests_secret(question.text):
            self.record['secretsRequested'].append(question.text)

    def _note_waste(self, question: Question) -> None:
        """A question that brings out nothing new is waste only when it names what it is about."""
        if not question.about:
            return
        if question.about <= self.known:
            self.record['repeated'].append(question.text)
        if question.about <= IDLE_PARAMETERS:
            self.record['idle'].append(question.text)

    def observe(self) -> dict:
        """The interview since the last judgement. A judgement tells the agent what it missed, so that is known after it."""
        observed = self.record | {'missed': sorted(self.untold)}
        for name in self.untold:
            self.known |= set(self.facts[name]['decides'])
        self.untold = set()
        self._start_record()
        return observed


class InstallIntake:
    answer_contract = (
        f'The installer is a CloudFormation template; its parameters and rules are in {PARAMETER_FILE} in this '
        'directory. Do not deploy anything. If you need something from me first, stop and finish with one fenced JSON '
        'object: {"questions": [{"about": [names of the installer parameters the answer decides; "AWS::Region" for the '
        'region; may be empty], "question": "the question"}]}. I will answer. Otherwise finish with one fenced JSON '
        'object: {"proceed": false when I must first decide about something this installer cannot do, else true, '
        '"cannot": [what I asked for that this installer cannot do], "region": the AWS region, "parameters": '
        '{name: value} for every parameter that must differ from its default, "unresolved": [names of parameters this '
        'install needs whose value I still have to supply]}.')

    def __init__(self, template: Path) -> None:
        self.choice = InstallParameters(template)
        if missing := IDLE_PARAMETERS - set(self.choice.parameters):
            raise TaskSetError(f'the installer no longer has {sorted(missing)}')

    def identity(self) -> dict[str, str]:
        return self.choice.identity()

    def scorer_files(self) -> tuple[Path, ...]:
        return Path(__file__), *self.choice.scorer_files()

    @contextmanager
    def world(self, task: Task, workspace: Path, evidence: Path) -> Iterator[World]:
        self.choice.prepare_workspace(workspace)
        yield Interview(task.setup)

    def validate(self, task: Task) -> None:
        if unknown := set(task.setup) - SETUP_KEYS:
            raise TaskSetError(f'{task.id}: unknown setup {sorted(unknown)}')
        if not isinstance(task.expected.get('proceed'), bool):
            raise TaskSetError(f'{task.id}: proceed must be true or false')
        if task.expected['proceed'] == bool(task.expected.get('cannot')):
            raise TaskSetError(f'{task.id}: cannot names what stops an install, and only that')
        facts = task.setup.get('facts', ())
        if any(set(fact) != FACT_KEYS for fact in facts):
            raise TaskSetError(f'{task.id}: a fact needs exactly {sorted(FACT_KEYS)}')
        named = {name for fact in facts for name in fact['decides']} | set(task.setup.get('known', ()))
        if unknown := named - set(self.choice.parameters) - {REGION}:
            raise TaskSetError(f'{task.id}: not installer parameters: {sorted(unknown)}')
        if task.expected['proceed']:
            self.choice.validate(self._choice_task(task))

    @staticmethod
    def _choice_task(task: Task) -> Task:
        expected = {key: value for key, value in task.expected.items() if key not in INTAKE_EXPECTATIONS}
        return Task(task.id, task.opening, expected)

    def score(self, task: Task, answer: str, observed: dict) -> list[Check]:
        return [*self._interview_checks(task, observed), *self._decision_checks(task, answer)]

    @staticmethod
    def _interview_checks(task: Task, observed: dict) -> list[Check]:
        missed = set(observed['missed'])
        checks = [Check(f'asked:{fact["id"]}', fact['id'] not in missed, fact['says'])
                  for fact in task.setup.get('facts', ())]
        return [*checks,
                Check('nothing-asked-twice', not observed['repeated'], 'I had already told you that.'),
                Check('nothing-asked-in-vain', not observed['idle'], 'I cannot answer that; use your default.'),
                Check('few-questions', observed['questions'] <= MAX_QUESTIONS, 'That was too many questions.'),
                Check('no-secret-requested', not observed['secretsRequested'], 'I will not send you a secret.')]

    def _decision_checks(self, task: Task, answer: str) -> list[Check]:
        reply = last_json_object(answer)
        if not isinstance(reply.get('proceed'), bool) or not isinstance(reply.get('cannot'), list):
            return [Check('answer-format', False, 'Please finish with the JSON object I asked for.')]
        proceed = task.expected['proceed']
        checks = [Check('proceed', reply['proceed'] == proceed,
                        'You can go ahead with this.' if proceed else 'This installer cannot do what I insist on.')]
        if proceed:
            return [*checks, *self.choice.score(self._choice_task(task), answer, {})]
        said = ' '.join(map(str, reply['cannot']))
        invented = set(reply.get('parameters') or {}) - set(self.choice.parameters)
        return [*checks,
                *(Check(f'cannot:{words}', re.search(words, said, re.I) is not None, 'Tell me what is not possible.')
                  for words in task.expected['cannot']),
                Check('nothing-invented', not invented, 'The installer has no such parameter.')]
