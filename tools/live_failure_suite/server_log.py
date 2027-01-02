"""Lines of the server's own log, selected by time and never by how many a task wrote."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import datetime as dt
import re
from typing import Any, Iterable

from .aws_calls import AwsCall
from .fault_agent import AGENT_CONTAINER
from .gate_stack import as_utc

LOG_GROUP_RESOURCE = "ApplicationLogs"
READ_LOG_CALL = "logs filter-log-events"
# A healthy server writes hundreds of lines a minute about requests and health checks; these are the others.
TROUBLE = "?Warning ?Error ?Fatal ?Exception ?Unhealthy"
REFUSED_ACTIONS = '"not authorized to perform"'
# One read stays well inside the time limit of one AWS call.
PART_SECONDS = 900
LINES_PER_PART = 2000
REFUSED_ACTION_RE = re.compile(r"not authorized to perform:? ([a-z0-9-]+:\w+)")
READ_ACTION_RE = re.compile(r":(Get|List|Describe|Head)")


@dataclass(frozen=True)
class ServerLog:
    aws: AwsCall
    group: str

    def case_lines(self, window: tuple[str, str], terms: Iterable[str]) -> list[dict[str, Any]]:
        """The lines of a case that report trouble, and those that hold one of its terms."""
        return self.read(window, [TROUBLE, *(f'"{term}"' for term in terms)])

    def read(self, window: tuple[str, str], patterns: Iterable[str]) -> list[dict[str, Any]]:
        """Every line of the window that a pattern selects; a part that was cut says so in a line of its own."""
        ends = as_utc(window[1])
        lines, part = [], as_utc(window[0])
        while part < ends:
            until = min(part + dt.timedelta(seconds=PART_SECONDS), ends)
            for pattern in patterns:
                lines += self._part((part, until), pattern)
            part = until
        return lines

    def _part(self, span: tuple[dt.datetime, dt.datetime], pattern: str) -> list[dict[str, Any]]:
        start, end = (str(int(moment.timestamp() * 1000)) for moment in span)
        found = self.aws(
            *READ_LOG_CALL.split(), "--log-group-name", self.group, "--start-time", start, "--end-time", end,
            "--filter-pattern", pattern, "--max-items", str(LINES_PER_PART))
        lines = [{"at": _utc(event["timestamp"]), "stream": event["logStreamName"], "line": event["message"]}
                 for event in found.get("events") or []]
        if found.get("NextToken"):
            lines.append({"at": lines[-1]["at"] if lines else _utc(int(start)),
                          "cut": f"only the first {LINES_PER_PART} lines up to {_utc(int(end))} were read"})
        return lines


def _utc(milliseconds: int) -> str:
    return dt.datetime.fromtimestamp(milliseconds / 1000, dt.timezone.utc).isoformat()


def _is_exempt_refusal(
    line: dict[str, Any],
    action: str,
    exempt: tuple[tuple[tuple[dt.datetime, dt.datetime], frozenset[str]], ...],
) -> bool:
    if not exempt:
        return False
    at_raw = line.get("at")
    if not isinstance(at_raw, str) or not at_raw:
        return False
    at = as_utc(at_raw)
    return any(start <= at <= end and action in actions for (start, end), actions in exempt)


def refused_actions(
    lines: Iterable[dict[str, Any]],
    exempt: Iterable[tuple[tuple[str, str], frozenset[str]]] = (),
) -> dict[str, int]:
    """How often AWS refused the server each action it names, except those a case denied on purpose. The agent of the
    hard-kill install logs to the same group."""
    parsed_exempt = tuple(((as_utc(start), as_utc(end)), actions) for (start, end), actions in exempt)
    counts: Counter[str] = Counter()
    for line in lines:
        if line.get("stream", "").startswith(f"{AGENT_CONTAINER}/"):
            continue
        match = REFUSED_ACTION_RE.search(line.get("line", ""))
        if match and not _is_exempt_refusal(line, match[1], parsed_exempt):
            counts[match[1]] += 1
    return dict(counts)


def repeated_write_refusals(refused: dict[str, int]) -> list[str]:
    return [f"AWS refused the server {action} {count} times" for action, count in sorted(refused.items())
            if count > 1 and not READ_ACTION_RE.search(action)]
