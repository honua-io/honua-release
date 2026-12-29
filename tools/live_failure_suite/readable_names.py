"""Says in short words which alarm or task a fact is about, before the redaction removes their long names."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

TASK_ARN_RE = re.compile(r"arn:aws[a-z-]*:ecs:[\w-]*:\d{12}:task/(?:[\w-]+/)?([0-9a-f]{32})(?!\w)")
TASK_ID_RE = re.compile(r"[0-9a-f]{32}")
WORKER_FIELD = "worker"


@dataclass(frozen=True)
class ReadableNames:
    """Rewrites only the names of the install's own alarms, and the ids of tasks where a fact says it holds one."""

    alarms: dict[str, str]

    def in_value(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {name: _worker(item) if name == WORKER_FIELD else self.in_value(item)
                    for name, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.in_value(item) for item in value]
        return self._in_text(value) if isinstance(value, str) else value

    def _in_text(self, text: str) -> str:
        text = TASK_ARN_RE.sub(r"task \1", text)
        if not self.alarms:
            return text
        names = "|".join(map(re.escape, self.alarms))
        return re.sub(rf"(?<![\w-])(?:{names})(?![\w-])", lambda match: self.alarms[match[0]], text)


def _worker(value: Any) -> Any:
    """The worker of an import is the task it runs on."""
    return f"task {value}" if isinstance(value, str) and TASK_ID_RE.fullmatch(value) else value
