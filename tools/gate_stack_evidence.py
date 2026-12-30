"""What a gate keeps of the answers and log lines of an install it is about to delete, with no credential in it."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
import json
from pathlib import Path
import re
import threading
from typing import Any
from urllib.parse import urlsplit

from live_failure_suite.assertions import redact_value

REDACTED = '<redacted>'
BODY_LIMIT = 4000
TEXT_LIMIT = 16_000
ANSWER_LIMIT = 200
# Which hop answered, and what it advised; headers that can carry a credential are never kept.
KEPT_HEADERS = ('age', 'cache-control', 'content-type', 'date', 'grpc-message', 'grpc-status', 'retry-after', 'server',
                'via', 'x-amz-cf-pop', 'x-amzn-trace-id', 'x-amzn-waf-action', 'x-cache',
                'x-correlation-id', 'x-request-id')
SECRET_WORDS = (r'(?:password|passwd|pwd|secret|token|cookie|session|authorization|credential|csrf|api[-_ ]?key'
                r'|(?:signing|access|private)[-_ ]?key|connection[-_ ]?string)')
SECRET_NAME_RE = re.compile(SECRET_WORDS, re.I)
CREDENTIAL_LINE_RE = re.compile(r'((?:authorization|cookie)[\\"\']*\s*[:=]).*', re.I)
CREDENTIAL_RES = (
    re.compile(r'\bhnua_[\w-]+'),
    re.compile(r'\b(?:bearer|basic)\s+[\w.~+/=-]{20,}', re.I),
    re.compile(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'),
    re.compile(r'(?<=://)[^\s/]{1,300}@'),
    re.compile(r'[\w.+-]{1,64}@(?!sha256:)[\w.-]{1,255}'),
    re.compile(r'(?<=[?&])(?:code|state|sig|signature|x-amz-[\w-]+)=[^&\s"\']+', re.I),
)
# Each kind keeps its own mark, so a reader still sees whether a request came through the edge or from inside.
# A mark holds no space, so a resource name around it is still removed whole.
HOST_MARKS = (
    (re.compile(r'\b[\w-]{1,63}\.cloudfront\.net\b', re.I), '<public-host>'),
    (re.compile(r'\b[\w-]{1,63}\.auth\.[\w-]{1,63}\.amazoncognito\.com\b', re.I), '<sign-in-host>'),
    # A service's own endpoint names no install and says which dependency failed.
    (re.compile(r'(?<![\w.-])(?!(?:s3|[a-z-]{2,40})(?:\.[a-z]{2}(?:-[a-z]+){1,3}-\d)?\.amazonaws\.com\b)'
                r'[\w-]{1,63}(?:\.[\w-]{1,63}){0,8}\.amazonaws\.com\b', re.I), '<aws-host>'),
    (re.compile(r'\bip(?:-\d{1,3}){4}(?:\.[\w-]{1,63}){0,4}\b', re.I), '<machine>'),
    (re.compile(r'(?<![\w.])(?<!Version=)(?!127\.|0\.0\.0\.0)\d{1,3}(?:\.\d{1,3}){3}(?!\w|\.\w)'), '<address>'),
    (re.compile(r'(?<![\w:.])(?=[0-9a-f]{1,4}:)(?=[a-f:]{0,39}\d)(?=[0-9a-f:]{0,39}::|(?:[0-9a-f]{1,4}:){7})[0-9a-f:]{3,39}(?![\w:])', re.I),
     '<address>'),
)
# The host of a connection string, which may be a plain name. A mark that already stands there is kept.
CONNECTION_HOST_RE = re.compile(r'\b((?:host|server)\s*=\s*)(?!<)[^\s;,"\'\\&]+', re.I)
HOST_MARK_RE = re.compile('(' + '|'.join(sorted({mark for _, mark in HOST_MARKS})) + ')')
NAMED_SECRET_RE = re.compile(
    rf'({SECRET_WORDS}\w{{0,40}}[\\"\']*(?:\s*[:=]\s*|\s+is\s+(?=[\"\']|\S{{0,200}}\d)|\s+(?=\')))'
    r'(\\"(?:(?!\\").)*\\"|"(?:[^"\\]|\\.)*"|\'[^\']*\'|[^\s"\',;&]+)', re.I)
LONG_VALUE_RE = re.compile(r'(sha256:(?=[0-9a-f]{64}\b)|\btask (?=[0-9a-f]{32}\b))?([\w.~+/=-]{32,})')
HEXADECIMAL_RE = re.compile(r'[0-9a-f]{32}|[0-9a-f]{64}')
TRACE_PARENT = '00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}'
TRACE_ID_RE = re.compile(rf'[0-9a-f]{{32}}|{TRACE_PARENT}')
TRACE_PARENT_RE = re.compile(TRACE_PARENT)
TYPE_NAME_RE = re.compile(r'(?:Honua|Microsoft|System|Npgsql)(?:\.(?:[A-Z]{1,6}[a-z]{2,20}){1,8}[A-Z]{0,6}\d{0,4}){1,12}')
READABLE_FIELDS = {'traceid': TRACE_ID_RE, '@tr': TRACE_ID_RE, 'correlationid': TRACE_PARENT_RE,
                   'x-correlation-id': TRACE_PARENT_RE, 'sourcecontext': TYPE_NAME_RE}
PUBLIC_ID_RE = re.compile(
    r'Root=1-[0-9a-f]{8}-[0-9a-f]{24}|[0-9a-f]{40}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
# A path, a type name or a resource name: words and small numbers, unlike a generated value.
READABLE_NAME_RE = re.compile(r'(?:(?:[A-Za-z]{1,30}\d{0,4}|\d{1,6})?[/._-])*(?:[A-Za-z]{1,30}\d{0,4}|\d{1,6})?')


def _with_hosts_marked(text: str) -> str:
    for pattern, mark in HOST_MARKS:
        text = pattern.sub(mark, text)
    return text


def _only_host_marks(value: str) -> str:
    """The marks of the hosts in a value that is removed, with everything beside them removed."""
    pieces = HOST_MARK_RE.split(_with_hosts_marked(value))
    return ''.join(piece if HOST_MARK_RE.fullmatch(piece) or not piece.strip('/.') else REDACTED for piece in pieces)


def _without_generated_value(match: re.Match[str]) -> str:
    label, value = match.groups()
    readable = (HEXADECIMAL_RE.fullmatch(value) if label
                else PUBLIC_ID_RE.fullmatch(value) or READABLE_NAME_RE.fullmatch(value))
    return match.group() if readable else f'{label or ""}{_only_host_marks(value)}'


def without_credentials(text: str) -> str:
    text = CREDENTIAL_LINE_RE.sub(rf'\1{REDACTED}', text)
    for pattern in CREDENTIAL_RES:
        text = pattern.sub(REDACTED, text)
    text = NAMED_SECRET_RE.sub(rf'\1{REDACTED}', text)
    text = _with_hosts_marked(redact_value(LONG_VALUE_RE.sub(_without_generated_value, text)))
    return CONNECTION_HOST_RE.sub(r'\1<host>', text)


def _is_secret_field(name: str, owner: dict[str, Any]) -> bool:
    """A field named like a credential, or the value beside such a name."""
    label = name if name.lower() != 'value' else ' '.join(str(owner.get(key, '')) for key in ('name', 'Name', 'key', 'Key'))
    return SECRET_NAME_RE.search(label) is not None


def _is_readable_field(name: str, item: Any) -> bool:
    """A trace id or a logger name: long, but known by its field and shape not to be a credential."""
    shape = READABLE_FIELDS.get(name.lower())
    return (shape is not None and isinstance(item, str) and shape.fullmatch(item) is not None
            and not any(pattern.search(item) for pattern in CREDENTIAL_RES))


def redacted(value: Any) -> Any:
    """The value without credentials: fields named like one lose their value, and all text is searched for them."""
    if isinstance(value, dict):
        return {name: REDACTED if isinstance(item, (str, list, dict)) and _is_secret_field(str(name), value)
                else item if _is_readable_field(str(name), item) else redacted(item) for name, item in value.items()}
    if isinstance(value, list):
        return [redacted(item) for item in value]
    return redacted_text(value) if isinstance(value, str) else value


def _bounded(text: str) -> str:
    """The start of a long text, cut between words: half a credential would not be recognised as one."""
    if len(text) <= TEXT_LIMIT:
        return text
    end = max(text.rfind(space, 0, TEXT_LIMIT) for space in ' \n')
    return text[:end] if end > 0 else REDACTED


def redacted_text(text: str) -> str:
    """Text that may be a JSON document, as a response body or a structured log line is."""
    text = _bounded(text)
    try:
        document = json.loads(text)
    except ValueError:
        return without_credentials(text)
    return json.dumps(redacted(document)) if isinstance(document, (dict, list)) else without_credentials(text)


@dataclass
class AnswerLog:
    """Every answer that was not the expected one, written out at once so that a later failure cannot lose it."""

    path: Path | None = None
    answers: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._write()

    def keep(self, step: str, response: Any) -> None:
        headers = {name.lower(): value for name, value in response.headers.items()}
        self._add({'step': step, 'status': response.status_code,
                   'headers': redacted({name: headers[name] for name in KEPT_HEADERS if name in headers}),
                   'body': redacted_text(response.text)[:BODY_LIMIT]})

    def keep_silence(self, step: str, error: Exception) -> None:
        self._add({'step': step, 'status': 0, 'error': type(error).__name__})

    def _add(self, answer: dict[str, Any]) -> None:
        with self._lock:
            self.total += 1
            self.answers = [*self.answers, answer][-ANSWER_LIMIT:]
            self._write()

    def _write(self) -> None:
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({'total': self.total, 'answers': self.answers}, indent=2) + '\n',
                                 encoding='utf-8')


def recording(send: Callable[..., Any], log: AnswerLog) -> Callable[..., Any]:
    """The same HTTP sender, with every refused or missing answer kept in the log."""
    def sent(method: str, url: str, **options: Any) -> Any:
        step = f'{method} {urlsplit(url).path}'
        try:
            response = send(method, url, **options)
        except OSError as error:
            log.keep_silence(step, error)
            raise
        if not HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
            log.keep(step, response)
        return response
    return sent
