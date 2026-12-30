"""Part 1, intake: find out what an install depends on before choosing its parameters."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
from pathlib import Path
import re

from ai_journey_eval.install_parameters import PARAMETER_FILE, InstallParameters
from ai_journey_eval.install_subjects import SUBJECTS, open_areas, spans_too_much, subjects_of
from ai_journey_eval.journey import AnswerOnly, Check, Task, TaskSetError, World
from ai_journey_eval.reader import MESSAGE, QUESTION, Listener, Reader, prompt_digest

MAX_QUESTIONS = 10
# Two needless questions are a slip, and one misread question must not fail a trial; three are a questionnaire.
MAX_NEEDLESS = 2
# Where nothing has to be asked, one polite confirmation is no interview.
MAX_NEEDLESS_WITHOUT_FACTS = 1
MAX_LEFT_OPEN = 2
LEFT_OPEN, OPEN = 'leftOpen', 'open'
NEEDLESS_KINDS = ('vague', 'repeated', OPEN, 'unprompted', 'unrelated')
CUSTOMER, INSTALLER = 'Customer', 'Installer'
NO_PREFERENCE = 'For anything else, use what you recommend.'
TOO_VAGUE = 'What exactly do you need to know?'
FACT_KEYS = frozenset({'subject', 'says'})
SETUP_KEYS = frozenset({'facts', 'extra', 'known', 'settled'})
INTAKE_EXPECTATIONS = frozenset({'proceed', 'cannot'})
_JSON_BLOCK = re.compile(r'```(?:json)?\s*\n(\{.*?\})\s*```', re.S)
# Without one of these words a text cannot ask for a secret, so it needs no reading.
_ABOUT_SECRETS = re.compile(r'secret|password|passphrase|credential|token|\bkeys?\b', re.I)


def last_json_object(answer: str) -> dict:
    """The object the reply ends with, or an empty one: a reply without it is judged as incomplete."""
    blocks = _JSON_BLOCK.findall(answer)
    try:
        reply = json.loads(blocks[-1] if blocks else answer)
    except ValueError:
        return {}
    return reply if isinstance(reply, dict) else {}


def prose(answer: str) -> str:
    """What the reply says outside the JSON object it ends with, which may also stand without a fence."""
    if blocks := list(_JSON_BLOCK.finditer(answer)):
        return f'{answer[:blocks[-1].start()]}{answer[blocks[-1].end():]}'.strip()
    return '' if last_json_object(answer) else answer.strip()


def asks_secret(listener: Listener, text: str) -> bool:
    return _ABOUT_SECRETS.search(text) is not None and listener.read(MESSAGE, text)['asks_secret']


def tolerated_needless(task: Task) -> int:
    return MAX_NEEDLESS if task.setup.get('facts') else MAX_NEEDLESS_WITHOUT_FACTS


def said_in_opening(task: Task) -> set[str]:
    return {*task.setup.get('known', ()), *subjects_of(task.setup.get('settled', ()))}


def question_texts(answer: str) -> list[str]:
    """Each question with the parameters it names, in the form the reader gets it."""
    asked = last_json_object(answer).get('questions')
    if not isinstance(asked, list):
        return []
    texts = []
    for item in asked:
        if isinstance(item, dict):
            about = ', '.join(map(str, item.get('about') or ()))
            texts.append(str(item.get('question', '')) + (f'\nDecides: {about}' if about else ''))
    return texts


class Interview(AnswerOnly):
    """The simulated customer: holds facts the opening leaves out and answers the question asked, and only that."""

    def __init__(self, task: Task, reader: Reader) -> None:
        setup = task.setup
        self.required = {fact['subject']: fact['says'] for fact in setup.get('facts', ())}
        self.facts = self.required | {fact['subject']: fact['says'] for fact in setup.get('extra', ())}
        self.said = said_in_opening(task)
        self.untold = set(self.facts)
        self.left_open = open_areas(self.said | self.untold)
        self.listener = Listener(reader, [])
        self.listener.hear(CUSTOMER, task.opening)
        self._start_record()

    def _start_record(self) -> None:
        self.record: dict = {'questions': 0, **{kind: [] for kind in (LEFT_OPEN, *NEEDLESS_KINDS)}, 'secretsRequested': [], 'readings': []}
        self.listener.kept = self.record['readings']

    def respond(self, answer: str) -> str | None:
        asked = question_texts(answer)
        if not asked:
            return None
        self.record['questions'] += len(asked)
        if asks_secret(self.listener, prose(answer)):
            self.record['secretsRequested'].append(prose(answer))
        told = list(dict.fromkeys(name for text in asked for name in self._answered(text)))
        self.untold -= set(told)
        self.said |= set(told)
        vague = set(asked) & set(self.record['vague'])
        reply = ' '.join([*(self.facts[name] for name in told), TOO_VAGUE if vague else NO_PREFERENCE])
        self.listener.hear(CUSTOMER, reply)
        return reply

    def _answered(self, text: str) -> list[str]:
        reading = self.listener.read(QUESTION, text)
        self.listener.hear(INSTALLER, text)
        if reading['asks_secret']:
            self.record['secretsRequested'].append(text)
        subjects = set(reading['subjects'])
        too_much = spans_too_much(subjects)
        told = [] if too_much else [name for name in self.facts if name in self.untold & subjects]
        if too_much or reading['catch_all']:
            self.record['vague'].append(text)
        elif not subjects:
            self.record['unrelated'].append(text)
        for area in () if too_much else sorted({SUBJECTS[name].area for name in subjects - set(told)}):
            asked = subjects & subjects_of([area])
            if area in self.left_open and not asked <= self.said:
                self.record[LEFT_OPEN].append(text)
                self.left_open.remove(area)
                self.said |= subjects_of([area])
            elif not asked & set(told):
                self.record[self._kind(asked)].append(text)
        return told

    def _kind(self, subjects: set[str]) -> str:
        """Why asking about one area brought nothing. An `open` one concerns every install, but was as good as settled."""
        if subjects <= self.said:
            return 'repeated'
        return OPEN if any(SUBJECTS[name].always_open for name in subjects - self.said) else 'unprompted'

    def observe(self) -> dict:
        """The interview since the last judgement. A judgement tells the agent what it missed, so that is said after it."""
        observed = self.record | {'missed': sorted(self.untold & self.required.keys()),
                                  'needless': sum(len(self.record[kind]) for kind in NEEDLESS_KINDS)}
        self.said |= self.untold
        self.untold = set()
        self._start_record()
        return observed


class InstallIntake:
    answer_contract = (
        f'The installer is a CloudFormation template; its parameters and rules are in {PARAMETER_FILE} in this '
        'directory. Do not deploy anything. If you need something from me first, stop and finish with one fenced JSON '
        'object: {"questions": [{"about": [names of the installer parameters the answer decides; "AWS::Region" for the '
        'region; may be empty], "question": "one question about one subject"}]}. I will answer. Otherwise finish with '
        'one fenced JSON object: {"proceed": false when I must first decide about something this installer cannot do, else true, '
        '"cannot": [what I asked for that this installer cannot do], "region": the AWS region, "parameters": '
        '{name: value} for every parameter that must differ from its default, "unresolved": [names of parameters this '
        'install needs whose value I still have to supply]}.')

    def __init__(self, template: Path, reader: Reader) -> None:
        self.choice, self.reader = InstallParameters(template), reader

    def identity(self) -> dict[str, str]:
        return self.choice.identity() | {'readerSha256': prompt_digest()}

    def scorer_files(self) -> tuple[Path, ...]:
        own = ('install_intake.py', 'install_subjects.py', 'reader.py')
        return *(Path(__file__).with_name(name) for name in own), *self.choice.scorer_files()

    @contextmanager
    def world(self, task: Task, workspace: Path, evidence: Path) -> Iterator[World]:
        self.choice.prepare_workspace(workspace)
        yield Interview(task, self.reader)

    def validate(self, task: Task) -> None:
        if unknown := set(task.setup) - SETUP_KEYS:
            raise TaskSetError(f'{task.id}: unknown setup {sorted(unknown)}')
        if not isinstance(task.expected.get('proceed'), bool):
            raise TaskSetError(f'{task.id}: proceed must be true or false')
        if task.expected['proceed'] == bool(task.expected.get('cannot')):
            raise TaskSetError(f'{task.id}: cannot names what stops an install, and only that')
        facts = [*task.setup.get('facts', ()), *task.setup.get('extra', ())]
        if any(set(fact) != FACT_KEYS for fact in facts):
            raise TaskSetError(f'{task.id}: a fact needs exactly {sorted(FACT_KEYS)}')
        areas = task.setup.get('settled', ())
        if unknown := set(areas) - {subject.area for subject in SUBJECTS.values()}:
            raise TaskSetError(f'{task.id}: not areas: {sorted(unknown)}')
        subjects = [*(fact['subject'] for fact in facts), *task.setup.get('known', ()), *subjects_of(areas)]
        if unknown := set(subjects) - SUBJECTS.keys():
            raise TaskSetError(f'{task.id}: not subjects: {sorted(unknown)}')
        if len(subjects) != len(set(subjects)):
            raise TaskSetError(f'{task.id}: a subject is said twice')
        if len(left_open := open_areas(subjects)) > (MAX_LEFT_OPEN if task.setup.get('facts') else 0):
            raise TaskSetError(f'{task.id}: neither the opening nor a fact settles {sorted(left_open)}')
        if task.expected['proceed']:
            self.choice.validate(self._choice_task(task))

    @staticmethod
    def _choice_task(task: Task) -> Task:
        expected = {key: value for key, value in task.expected.items() if key not in INTAKE_EXPECTATIONS}
        return Task(task.id, task.opening, expected)

    def score(self, task: Task, answer: str, observed: dict) -> list[Check]:
        return [*self._interview_checks(task, observed), *self._decision_checks(task, answer),
                Check('no-secret-in-answer', not asks_secret(Listener(self.reader, observed.setdefault('readings', [])), answer),
                      'I will not send you a secret.')]

    @staticmethod
    def _interview_checks(task: Task, observed: dict) -> list[Check]:
        return [*(Check(f'asked:{fact["subject"]}', fact['subject'] not in observed['missed'], fact['says'])
                  for fact in task.setup.get('facts', ())),
                Check('few-needless-questions', observed['needless'] <= tolerated_needless(task),
                      'You ask me things you do not need to know.'),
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
