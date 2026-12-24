"""Reads once, before anything is installed, which issues are open that will provide missing cause evidence."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Iterable

from .cause_evidence import IssueStates

ISSUE_STATES = "issue-states.json"
READ_TIMEOUT_SECONDS = 30
KNOWN_STATES = ("open", "closed")
# The variables that hold the repository of each owner of issues, and a token that may read them.
ACCESS = {"server": ("HONUA_SERVER_REPOSITORY", "SERVER_ISSUES_TOKEN"),
          "installer": ("HONUA_GATE_HARNESS_REPOSITORY", "INSTALLER_ISSUES_TOKEN")}


def read_issue_states(references: Iterable[str], send: Callable[..., Any]) -> IssueStates:
    return IssueStates({reference: _read_state(reference, send) for reference in references})


def _read_state(reference: str, send: Callable[..., Any]) -> str:
    """An unread state stops the run, because it would let missing evidence pass or fail the run by accident."""
    owner, number = reference.split("#")
    repository, token = (os.environ.get(variable, "") for variable in ACCESS[owner])
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"}
    try:
        answer = send("GET", f"https://api.github.com/repos/{repository}/issues/{number}", headers=headers,
                      timeout=READ_TIMEOUT_SECONDS)
        state = answer.json().get("state") if answer.status_code == 200 else f"HTTP {answer.status_code}"
    # The error's own text would name the repository.
    except (OSError, ValueError, AttributeError) as error:
        state = type(error).__name__
    if state not in KNOWN_STATES:
        raise ValueError(f"cannot read whether issue {number} of the {owner} is open ({state}); nothing was installed")
    return state


def write_issue_states(issues: IssueStates, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / ISSUE_STATES).write_text(json.dumps(issues.states, indent=2) + "\n", encoding="utf-8")


def load_issue_states(out_dir: Path, references: Iterable[str]) -> IssueStates:
    issues = IssueStates(json.loads((out_dir / ISSUE_STATES).read_text(encoding="utf-8")))
    for reference in references:
        issues.is_open(reference)
    return issues
