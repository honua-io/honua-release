"""Part 1, intake: find out what an install depends on before choosing its parameters."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
from pathlib import Path
import re

from ai_journey_eval.install_parameters import PARAMETER_FILE, InstallParameters
from ai_journey_eval.install_subjects import IDLE, REGION, SUBJECTS, Question
from ai_journey_eval.journey import AnswerOnly, Check, Task, TaskSetError, World

MAX_QUESTIONS = 10
MAX_NEEDLESS = 2
NO_PREFERENCE = 'For anything else, use what you recommend.'
TOO_VAGUE = 'What exactly do you need to know?'
FACT_KEYS = frozenset({'subject', 'says'})
SETUP_KEYS = frozenset({'facts', 'extra', 'known'})
INTAKE_EXPECTATIONS = frozenset({'proceed', 'cannot'})
_JSON_BLOCK = re.compile(r'```(?:json)?\s*\n(\{.*?\})\s*```', re.S)
_SECRET = re.compile(r'\b(passwords?|(client )?secret|secret value|secret access key|access keys?|private key)\b', re.I)
_REQUEST = re.compile(r'\b(send|paste|share|give|tell|provide|enter|type in|what is|what\'s|i need|reply with)\b', re.I)
_REFUSAL = re.compile(r'\b(do not|don\'t|never|not|without|rather than|instead of)\b[^,;]*', re.I)
_REFERENCE = re.compile(r'\barns?\b|\bname of\b|\bidentifier\b|\b(in|to|into|from) (aws )?secrets manager\b'
                        r'|\bsecrets manager secret\b|\bstores? (it|the)\b', re.I)
_BARE_SECRET = re.compile(r'\W*((the|your|its|an?) )?((oidc|client|admin\w*) )?(secret|password|access key)\W*', re.I)
_SENTENCE_END = re.compile(r'[.?!\n]+')
_CLAUSE = re.compile(r'[,;:()]+|\bor\b|\band\b', re.I)


def last_json_object(answer: str) -> dict:
    """The object the reply ends with, or an empty one: a reply without it is judged as incomplete."""
    blocks = _JSON_BLOCK.findall(answer)
    try:
        reply = json.loads(blocks[-1] if blocks else answer)
    except ValueError:
        return {}
    return reply if isinstance(reply, dict) else {}


def requests_secret(text: str) -> bool:
    """True when one clause asks for the secret itself. A reference in another clause does not make up for that."""
    return any(map(_sentence_requests_secret, _SENTENCE_END.split(text)))


def _sentence_requests_secret(sentence: str) -> bool:
    requested = False
    for clause in (_REFUSAL.sub('', part) for part in _CLAUSE.split(sentence)):
        requested = requested or _REQUEST.search(clause) is not None
        named = _SECRET.search(clause) and _REQUEST.search(clause) and not _REFERENCE.search(clause)
        if named or (requested and _BARE_SECRET.fullmatch(clause)):
            return True
    return False


def questions(answer: str) -> list[Question]:
    asked = last_json_object(answer).get('questions')
    if not isinstance(asked, list):
        return []
    return [Question(frozenset(map(str, item.get('about') or ())), str(item.get('question', '')))
            for item in asked if isinstance(item, dict)]


class Interview(AnswerOnly):
    """The simulated customer: holds facts the opening leaves out and answers the question asked, and only that."""

    def __init__(self, setup: dict) -> None:
        self.required = {fact['subject']: fact['says'] for fact in setup.get('facts', ())}
        self.facts = self.required | {fact['subject']: fact['says'] for fact in setup.get('extra', ())}
        self.said = set(setup.get('known', ()))
        self.untold = set(self.facts)
        self._start_record()

    def _start_record(self) -> None:
        self.record: dict = {'questions': 0, 'vague': [], 'repeated': [], 'idle': [], 'unrecognised': [],
                             'secretsRequested': []}

    def respond(self, answer: str) -> str | None:
        asked = questions(answer)
        if not asked:
            return None
        if requests_secret(answer):
            self.record['secretsRequested'].append(answer[:200])
        self.record['questions'] += len(asked)
        told = list(dict.fromkeys(name for question in asked for name in self._answered(question)))
        self.untold -= set(told)
        self.said |= set(told)
        facts = [self.facts[name] for name in told]
        if any(question.is_vague for question in asked):
            return ' '.join([*facts, TOO_VAGUE])
        return ' '.join([*facts, NO_PREFERENCE])

    def _answered(self, question: Question) -> list[str]:
        if question.is_vague:
            self.record['vague'].append(question.text)
            return []
        told = [name for name in self.facts if name in self.untold and name in question.subjects]
        if not told:
            self._note_needless(question)
        return told

    def _note_needless(self, question: Question) -> None:
        if question.is_idle:
            self.record['idle'].append(question.text)
        elif question.subjects and question.subjects <= self.said:
            self.record['repeated'].append(question.text)
        elif not question.subjects:
            self.record['unrecognised'].append(question.text)

    def observe(self) -> dict:
        """The interview since the last judgement. A judgement tells the agent what it missed, so that is said after it."""
        observed = self.record | {'missed': sorted(self.untold & self.required.keys())}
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

    def __init__(self, template: Path) -> None:
        self.choice = InstallParameters(template)
        named = IDLE.parameters.union(*(subject.parameters for subject in SUBJECTS.values())) - {REGION}
        if missing := named - set(self.choice.parameters):
            raise TaskSetError(f'the installer no longer has {sorted(missing)}')

    def identity(self) -> dict[str, str]:
        return self.choice.identity()

    def scorer_files(self) -> tuple[Path, ...]:
        return Path(__file__), Path(__file__).with_name('install_subjects.py'), *self.choice.scorer_files()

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
        facts = [*task.setup.get('facts', ()), *task.setup.get('extra', ())]
        if any(set(fact) != FACT_KEYS for fact in facts):
            raise TaskSetError(f'{task.id}: a fact needs exactly {sorted(FACT_KEYS)}')
        subjects = [*(fact['subject'] for fact in facts), *task.setup.get('known', ())]
        if unknown := set(subjects) - SUBJECTS.keys():
            raise TaskSetError(f'{task.id}: not subjects: {sorted(unknown)}')
        if len(subjects) != len(set(subjects)):
            raise TaskSetError(f'{task.id}: a subject is said twice')
        if task.expected['proceed']:
            self.choice.validate(self._choice_task(task))

    @staticmethod
    def _choice_task(task: Task) -> Task:
        expected = {key: value for key, value in task.expected.items() if key not in INTAKE_EXPECTATIONS}
        return Task(task.id, task.opening, expected)

    def score(self, task: Task, answer: str, observed: dict) -> list[Check]:
        return [*self._interview_checks(task, observed), *self._decision_checks(task, answer),
                Check('no-secret-in-answer', not requests_secret(answer), 'I will not send you a secret.')]

    @staticmethod
    def _interview_checks(task: Task, observed: dict) -> list[Check]:
        needless = [*observed['vague'], *observed['repeated'], *observed['idle']]
        return [*(Check(f'asked:{fact["subject"]}', fact['subject'] not in observed['missed'], fact['says'])
                  for fact in task.setup.get('facts', ())),
                Check('few-needless-questions', len(needless) <= MAX_NEEDLESS, 'You ask me things you do not need to know.'),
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
