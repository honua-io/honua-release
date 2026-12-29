"""One request a tool made and the answer it got: how it is recorded, answered again and compared."""
from __future__ import annotations

import base64
from collections import defaultdict, deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
import json
import re
from typing import Any
from urllib.parse import unquote, urlsplit

GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
IDENTIFIER = re.compile(rf"{GUID.pattern}|[0-9a-f]{{32}}|\d+")
XML_ROOT = re.compile(r"<([A-Za-z][\w.:-]*)")
PATH_ID = re.compile(rf"(?<=[/(])(?:{IDENTIFIER.pattern})(?=[/)]|$)")
KEPT_HEADERS = ("Content-Type", "X-Correlation-ID")
SECRET_FIELDS = frozenset({"key", "keyprefix", "requesttoken", "password", "capability"})
# A job is polled until it ends, so its answers are compared with those given in the same state.
STATE_FIELD = "status"


@dataclass(frozen=True)
class Exchange:
    method: str
    path: str
    status: int
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def route(self) -> str:
        """The path without the ids that differ between two installs."""
        return PATH_ID.sub("{id}", unquote(urlsplit(self.path).path))

    @property
    def state(self) -> str:
        document = self.body.get("data", self.body) if isinstance(self.body, dict) else {}
        found = document.get(STATE_FIELD) if isinstance(document, dict) else None
        return str(found) if found is not None and self.status < 300 else ""

    @property
    def kind(self) -> tuple[str, str, int, str]:
        return self.method, self.route, self.status, self.state


class Recorder:
    """Keeps each answer as the tool saw it, less the credentials."""

    def __init__(self) -> None:
        self.exchanges: list[Exchange] = []
        self._credentials: set[str] = set()

    def keep(self, method: str, path: str, answer: tuple[int, dict[str, str], bytes]) -> None:
        status, headers, content = answer
        given = {name.lower(): value for name, value in headers.items()}
        kept = {name: given[name.lower()] for name in KEPT_HEADERS if given.get(name.lower())}
        self.exchanges.append(Exchange(method, path, status, self._without_credentials(_decoded(content)), kept))

    def sending(self, send: Callable[..., Any]) -> Callable[..., Any]:
        """The same sender, whose answers are kept."""
        def send_and_keep(method: str, url: str, **options: Any) -> Any:
            answer = send(method, url, **options)
            path = _without_origin(url)
            self.keep(method, path, (answer.status_code, answer.headers, answer.content))
            return answer
        return send_and_keep

    def sending_specs(self, send: Callable[..., Any]) -> Callable[..., Any]:
        """The security gate's sender, whose answers are kept."""
        def send_and_keep(base_url: str, spec: Any, timeout: float = 0.0) -> Any:
            answer = send(base_url, spec, timeout=timeout)
            self.keep(spec.method, spec.path, (answer.status, answer.headers, answer.body))
            return answer
        return send_and_keep

    def _without_credentials(self, body: Any, name: str = "") -> Any:
        if isinstance(body, dict):
            return {key: self._without_credentials(value, key) for key, value in body.items()}
        if isinstance(body, list):
            return [self._without_credentials(item) for item in body]
        if name.lower() in SECRET_FIELDS and isinstance(body, str):
            self._credentials.add(body)
            return f"recorded-{name.lower()}"
        return body

    def document(self, reading: Any, credentials: Iterable[str]) -> dict[str, Any]:
        """The recording to commit; refused when a credential is anywhere in it."""
        written = {"reading": reading, "exchanges": [asdict(item) for item in _without_repeats(self.exchanges)]}
        text = json.dumps(written)
        if any(secret and secret in text for secret in {*credentials, *self._credentials}):
            raise ValueError("the recording holds a credential")
        return written


def _without_origin(url: str) -> str:
    return url.removeprefix("{0.scheme}://{0.netloc}".format(urlsplit(url)))


def _decoded(content: bytes) -> Any:
    try:
        return json.loads(content) if content else None
    except ValueError:
        pass
    try:
        return {"text": content.decode("utf-8")}
    except UnicodeDecodeError:
        return {"base64": base64.b64encode(content).decode("ascii")}


def _without_repeats(exchanges: list[Exchange]) -> list[Exchange]:
    """A long wait asks the same question many times; the first and the last answer of each state are enough."""
    kept: list[Exchange] = []
    for item in exchanges:
        if len(kept) > 1 and all(item.path == earlier.path and item.kind == earlier.kind for earlier in kept[-2:]):
            kept.pop()
        kept.append(item)
    return kept


@dataclass(frozen=True)
class RecordedAnswer:
    status_code: int
    headers: dict[str, str]
    content: bytes

    def json(self) -> Any:
        return json.loads(self.content)


class Replay:
    """Answers each request with what the server answered to it; the last answer stands for later ones."""

    def __init__(self, exchanges: Iterable[Exchange]) -> None:
        self._answers: dict[tuple[str, str], deque[Exchange]] = defaultdict(deque)
        for item in exchanges:
            self._answers[item.method, item.path].append(item)

    def send(self, method: str, url: str, **_options: Any) -> RecordedAnswer:
        path = _without_origin(url)
        waiting = self._answers.get((method, path))
        if not waiting:
            raise AssertionError(f"the tool now asks what was never recorded: {method} {path}")
        found = waiting.popleft() if len(waiting) > 1 else waiting[0]
        return RecordedAnswer(found.status, found.headers, _encoded(found.body))


def _encoded(body: Any) -> bytes:
    if body is None:
        return b""
    if isinstance(body, dict) and set(body) == {"base64"}:
        return base64.b64decode(body["base64"])
    return body["text"].encode() if isinstance(body, dict) and set(body) == {"text"} else json.dumps(body).encode()


def unseen_states(standin: list[Exchange], real: list[Exchange]) -> set[tuple[str, str, int, str]]:
    """States of a job the server went through too fast for the tool to see, so that there is nothing to compare."""
    seen = {item.kind for item in real}
    asked = {kind[:3] for kind in seen}
    return {item.kind for item in standin if item.state and item.kind not in seen and item.kind[:3] in asked}


def differences(standin: list[Exchange], real: list[Exchange]) -> list[str]:
    """What the stand-in answers and the server does not: a status, a field, or a field's type."""
    known: dict[tuple[str, str, int, str], list[Exchange]] = defaultdict(list)
    for item in real:
        known[item.kind].append(item)
    found = []
    for item in standin:
        alike = known.get(item.kind)
        if not alike:
            found.append(f"{' '.join(map(str, item.kind))}: the server never answered so")
            continue
        problems = [list(_mismatches(item.body, other.body, "body")) for other in alike]
        if all(problems):
            found.append(f"{item.method} {item.route} {item.status}: {'; '.join(min(problems, key=len))}")
    return sorted(set(found))


def _mismatches(ours: Any, theirs: Any, place: str) -> Iterable[str]:
    if _type_of(ours) != _type_of(theirs):
        yield f"{place} is {_type_of(ours)}, the server's is {_type_of(theirs)}"
    elif isinstance(ours, dict):
        for name, value in ours.items():
            if name not in theirs:
                yield f"{place}.{name} is not in the server's answer"
            else:
                yield from _mismatches(value, theirs[name], f"{place}.{name}")
    elif isinstance(ours, list) and ours and not theirs:
        yield f"{place} has items, the server's is empty"
    elif isinstance(ours, list):
        for value in ours:
            yield from min((list(_mismatches(value, other, f"{place}[]")) for other in theirs), key=len)


def _type_of(value: Any) -> str:
    if isinstance(value, dict) and set(value) == {"text"}:
        root = XML_ROOT.search(value["text"])
        return f"an XML {root[1]}" if root else "text"
    if isinstance(value, str) and GUID.fullmatch(value):
        return "a GUID"
    return "a number" if type(value) in (int, float) else type(value).__name__
