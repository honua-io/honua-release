"""Every script a workflow or composite action runs from this repository's tools directory exists."""
from __future__ import annotations

from pathlib import Path
import re

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))
ACTIONS = sorted((ROOT / ".github/actions").glob("*/action.yml"))
# A path below another checkout (harness/tools/x.py, "$SERVER/tools/x.py") names that repository's file.
TOOL_PATH = re.compile(r'(?<![\w./}-])(?:\./|"?\$\{?GITHUB_WORKSPACE\}?/)?(tools/[\w./-]+\.py)\b')


def run_scripts(document: dict) -> list[str]:
    jobs = list((document.get("jobs") or {}).values()) + [document.get("runs") or {}]
    return [step["run"] for job in jobs for step in job.get("steps") or [] if "run" in step]


def called_tools(source: Path) -> set[str]:
    document = yaml.safe_load(source.read_text(encoding="utf-8"))
    return {path for script in run_scripts(document) for path in TOOL_PATH.findall(script)}


def test_the_search_finds_tool_paths_and_leaves_other_checkouts_alone():
    script = ('python3 tools/a.py\npython "$GITHUB_WORKSPACE/tools/b/c.py" x\n./tools/d.py\n'
              'python harness/tools/e.py\npython "$SERVER/tools/f.py"\n')
    assert set(TOOL_PATH.findall(script)) == {"tools/a.py", "tools/b/c.py", "tools/d.py"}


@pytest.mark.parametrize("source", WORKFLOWS + ACTIONS, ids=lambda path: str(path.relative_to(ROOT)))
def test_every_tool_a_workflow_runs_exists(source):
    missing = sorted(path for path in called_tools(source) if not (ROOT / path).is_file())
    assert not missing, f"{source.relative_to(ROOT)} runs tools that do not exist: {missing}"
