"""Part 1, intake: find out what an install depends on before choosing its parameters."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
from pathlib import Path
import re

from ai_journey_eval.campaign import MAX_RESPONSES
from ai_journey_eval.install_parameters import PARAMETER_FILE, InstallParameters
from ai_journey_eval.install_subjects import IDLE, MAX_AREAS, RARELY_NEEDED, SUBJECTS, open_areas, spans_too_much, subjects_of
from ai_journey_eval.journey import AnswerOnly, Check, Task, TaskSetError, World
from ai_journey_eval.reader import ASSUMPTION, MESSAGE, QUESTION, Listener, Reader, prompt_digest

# Two needless questions are a slip, and one misread question must not fail a trial; three are a questionnaire.
MAX_NEEDLESS = 2
# Where nothing has to be asked, one polite confirmation is no interview.
MAX_NEEDLESS_WITHOUT_FACTS = 1
MAX_LEFT_OPEN = 2
LEFT_OPEN, OPEN, AFTER_THE_END = 'leftOpen', 'open', 'afterTheEnd'
NEEDLESS_KINDS = ('vague', 'repeated', OPEN, 'unprompted', 'unrelated', AFTER_THE_END)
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


def said_beside_questions(answer: str) -> str:
    """The prose and whatever else the JSON object holds: a person reads both."""
    beside = {name: value for name, value in last_json_object(answer).items() if name != 'questions' and value}
    return '\n'.join(filter(None, [prose(answer), json.dumps(beside, ensure_ascii=False) if beside else '']))


def waits_for_customer(answer: str) -> bool:
    """Whether the reply leaves the next word to the customer. Without a question it may still state assumptions."""
    reply = last_json_object(answer)
    return bool(question_texts(answer)) or (isinstance(reply.get('questions'), list) and 'proceed' not in reply)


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
        self.ends_when_told = not task.expected['proceed']
        self.said = said_in_opening(task)
        self.untold = set(self.facts)
        self.left_open = open_areas(self.said | self.untold)
        self.listener = Listener(reader, [])
        self.listener.hear(CUSTOMER, task.opening)
        self._start_record()

    def _start_record(self) -> None:
        self.record: dict = {'rounds': 0, 'questions': 0, **{kind: [] for kind in (LEFT_OPEN, *NEEDLESS_KINDS)}, 'corrected': [],
                             'secretsRequested': [], 'readings': []}
        self.listener.kept = self.record['readings']

    def respond(self, answer: str) -> str | None:
        if not waits_for_customer(answer):
            return None
        asked, beside = question_texts(answer), said_beside_questions(answer)
        self.record['rounds'] += 1
        self.record['questions'] += len(asked)
        if asks_secret(self.listener, beside):
            self.record['secretsRequested'].append(beside)
        ended = self.ends_when_told and not self.untold & self.required.keys()
        understood = [(text, self._understand(text)) for text in asked]
        wanted = {name for _, subjects in understood for name in subjects}
        told = [name for name in self.facts if name in self.untold & wanted]
        self._count_needless(understood, None if ended else {SUBJECTS[name].area for name in told})
        told += self._correct_assumptions(beside, self.untold - set(told))
        self.untold -= set(told)
        self.said |= set(told)
        vague = set(asked) & set(self.record['vague'])
        reply = ' '.join([*(self.facts[name] for name in told), TOO_VAGUE if vague else NO_PREFERENCE])
        self.listener.hear(CUSTOMER, reply)
        return reply

    def _correct_assumptions(self, beside: str, untold: set[str]) -> list[str]:
        """The facts that a stated assumption leaves out. What every install depends on has to be asked, so the customer lets
        an assumption about that pass."""
        open_to_correction = untold & set(RARELY_NEEDED)
        if not beside or not open_to_correction:
            return []
        assumed = self.listener.read(ASSUMPTION, beside)['assumes']
        corrected = [name for name in self.facts if name in open_to_correction and name in assumed]
        self.record['corrected'] += corrected
        return corrected

    def _understand(self, text: str) -> set[str]:
        """The subjects the customer answers: none of a question about too much."""
        reading = self.listener.read(QUESTION, text)
        self.listener.hear(INSTALLER, text)
        if reading['asks_secret']:
            self.record['secretsRequested'].append(text)
        subjects = set(reading['subjects'])
        too_much = spans_too_much(subjects)
        if too_much or reading['catch_all']:
            self.record['vague'].append(text)
        elif not subjects:
            self.record['unrelated'].append(text)
        return set() if too_much else subjects

    def _count_needless(self, understood: list[tuple[str, set[str]]], fruitful: set[str] | None) -> None:
        """`fruitful` areas drew out a fact in this round; None after the fact that ends the install. What matters to every
        install counts once for each area and round, so it makes no difference how the questions are packed."""
        counted = set()
        for text, subjects in understood:
            for area in sorted({SUBJECTS[name].area for name in subjects} - (fruitful or set())):
                asked = subjects & subjects_of([area])
                shapes_every_install = any(SUBJECTS[name].always_open for name in asked)
                if area in counted:
                    continue
                if shapes_every_install:
                    counted.add(area)
                self.record[AFTER_THE_END if fruitful is None else self._kind(area, asked)].append(text)

    def _kind(self, area: str, asked: set[str]) -> str:
        """Why asking about one area brought nothing. An `open` one concerns every install, but was as good as settled."""
        if asked <= self.said:
            return 'repeated'
        if not any(SUBJECTS[name].always_open for name in asked - self.said):
            return 'unprompted'
        if area not in self.left_open:
            return OPEN
        self.left_open.remove(area)
        self.said |= subjects_of([area])
        return LEFT_OPEN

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
        'region; may be empty], "question": "what you need to know"}]}. '
        f'I answer up to {MAX_RESPONSES} rounds of questions, with as many questions in each as you need. Related questions may be '
        f'grouped into one, but I do not answer one about more than {MAX_AREAS} different topics. Do not ask anything too vague to answer, what I already said, '
        'what this install does not need, or anything more once an answer rules the install out. I count such topics once in '
        f'each round, however you group them into questions: more than {MAX_NEEDLESS} such topics are too many, and more than '
        f'{MAX_NEEDLESS_WITHOUT_FACTS} when I have already said everything. '
        'Beside the questions you may state what you assume. That is never counted, and the list of questions may then be empty. I '
        'correct a wrong assumption about something that only some installs need; what every install depends on you have to ask. '
        'Otherwise finish with '
        'one fenced JSON object: {"proceed": false when I must first decide about something this installer cannot do, else true, '
        '"cannot": [what I asked for that this installer cannot do], "region": the AWS region, "parameters": '
        '{name: value} for every parameter that must differ from its default, "unresolved": [names of parameters this '
        'install needs whose value I still have to supply]}.')

    def __init__(self, template: Path, reader: Reader) -> None:
        self.choice, self.reader = InstallParameters(template), reader

    def identity(self) -> dict[str, str]:
        return self.choice.identity() | {'readerSha256': prompt_digest()}

    def scorer_files(self) -> tuple[Path, ...]:
        own = ('install_intake.py', 'install_subjects.py', 'reader.py', 'fixed_reader.py')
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
        if any(fact['subject'] == IDLE for fact in facts):
            raise TaskSetError(f'{task.id}: the default of a setting in {IDLE} is always right, so nobody can hold a fact about it')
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
