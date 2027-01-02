"""GitHub refuses a workflow that gives a key twice; PyYAML silently keeps the last one."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
import yaml

GITHUB = Path(__file__).resolve().parents[1] / ".github"
FILES = sorted([*GITHUB.glob("workflows/*.yml"), *GITHUB.glob("actions/*/action.yml")])


def repeated_keys(text: str) -> list[str]:
    repeated: list[str] = []
    nodes = [yaml.compose(text, Loader=yaml.SafeLoader)]
    while nodes:
        node = nodes.pop()
        if isinstance(node, yaml.MappingNode):
            counts = Counter(key.value for key, _ in node.value)
            repeated += [key for key, count in counts.items() if count > 1]
            nodes += [value for _, value in node.value]
        elif isinstance(node, yaml.SequenceNode):
            nodes += node.value
    return repeated


def test_a_repeated_key_is_found_at_any_depth():
    assert repeated_keys("jobs:\n  a:\n    steps:\n      - {run: x, if: y, run: z}\n") == ["run"]


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.relative_to(GITHUB).as_posix())
def test_no_workflow_or_action_repeats_a_key(path):
    assert repeated_keys(path.read_text(encoding="utf-8")) == []
