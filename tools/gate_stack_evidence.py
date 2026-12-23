"""What a gate keeps of the answers and log lines of an install it is about to delete, with no credential in it."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

from live_failure_suite.assertions import redact_value

REDACTED = '<redacted>'
BODY_LIMIT = 4000
ANSWER_LIMIT = 200
# Which hop answered, and what it advised; headers that can carry a credential are never kept.
KEPT_HEADERS = ('age', 'cache-control', 'content-type', 'date', 'grpc-message', 'grpc-status', 'retry-after', 'server',
                'via', 'x-amz-cf-id', 'x-amz-cf-pop', 'x-amzn-trace-id', 'x-amzn-waf-action', 'x-cache',
                'x-correlation-id', 'x-request-id')
SECRET_WORDS = (r'(?:password|passwd|pwd|secret|token|cookie|authorization|credential|csrf|api[-_ ]?key'
                r'|(?:signing|access|private)[-_ ]?key|connection[-_ ]?string)')
SECRET_NAME_RE = re.compile(SECRET_WORDS, re.I)
CREDENTIAL_RES = (
    re.compile(r'eyJ[\w-]+\.[\w-]+\.[\w-]*'),
    re.compile(r'\bhnua_[\w-]+'),
    re.compile(r'\b(?:bearer|basic)\s+[\w.~+/=-]{20,}', re.I),
    re.compile(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'),
    re.compile(r'(?<=://)[^\s/@]+@'),
    re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+'),
    re.compile(r'(?<=[?&])(?:code|state|sig|signature|x-amz-[\w-]+)=[^&\s"\']+', re.I),
    # An opaque value; image digests and commit ids are plain hexadecimal and stay readable.
    re.compile(r'\b(?![0-9a-f]+\b)[\w-]{40,}\b'),
)
NAMED_SECRET_RE = re.compile(
    rf'({SECRET_WORDS}\w*[\\"\']*\s*[:=]\s*)(\\?"[^"]*"|\'[^\']*\'|[^\s"\',;&]+)', re.I)


def without_credentials(text: str) -> str:
    for pattern in CREDENTIAL_RES:
        text = pattern.sub(REDACTED, text)
    return redact_value(NAMED_SECRET_RE.sub(rf'\1{REDACTED}', text))


def redacted(value: Any) -> Any:
    """The value without credentials: fields named like one lose their value, and all text is searched for them."""
    if isinstance(value, dict):
        return {name: REDACTED if SECRET_NAME_RE.search(str(name)) and isinstance(item, (str, list)) else redacted(item)
                for name, item in value.items()}
    if isinstance(value, list):
        return [redacted(item) for item in value]
    return redacted_text(value) if isinstance(value, str) else value


def redacted_text(text: str) -> str:
    """Text that may be a JSON document, as a response body or a structured log line is."""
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

    def __post_init__(self) -> None:
        self._write()

    def keep(self, step: str, response: Any) -> None:
        headers = {name.lower(): value for name, value in response.headers.items()}
        self._add({'step': step, 'status': response.status_code,
                   'headers': {name: redacted(headers[name]) for name in KEPT_HEADERS if name in headers},
                   'body': redacted_text(response.text)[:BODY_LIMIT]})

    def keep_silence(self, step: str, error: Exception) -> None:
        self._add({'step': step, 'status': 0, 'error': type(error).__name__})

    def _add(self, answer: dict[str, Any]) -> None:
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
        if not response.ok:
            log.keep(step, response)
        return response
    return sent
