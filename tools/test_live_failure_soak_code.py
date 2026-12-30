"""The digest of the soak's code follows everything that decides what a soak does, and nothing else."""

from __future__ import annotations

import ast
from pathlib import Path
import subprocess

import pytest

from tools.live_failure_suite.soak.soak_code import CODE_PATHS, digest_of_code

TOOLS = Path(__file__).resolve().parent


def test_the_digest_follows_the_soaks_code_and_nothing_else(tmp_path):
    def git(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=a", "-c", "user.email=a@example.invalid",
                               *arguments], capture_output=True, text=True, check=False)

    def digest_after(path: str, content: str) -> str:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(content, encoding="utf-8")
        git("add", "."), git("commit", "-m", "x", "--no-gpg-sign")
        return digest_of_code("HEAD", git)

    git("init", "-b", "trunk")
    first = digest_after("tools/live_failure_suite/a.py", "x = 1")
    assert digest_after("README.md", "2") == first != digest_after("tools/live_failure_suite/a.py", "x = 2")
    with pytest.raises(ValueError, match="cannot be read"):
        digest_of_code("0" * 40, git)


def imported_tools(source: Path) -> set[str]:
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module and not node.level}
    return {f"tools/{name.split('.')[0]}.py" for name in names if (TOOLS / f"{name.split('.')[0]}.py").exists()}


def test_every_tool_the_soak_uses_directly_is_part_of_its_code():
    sources = [*(TOOLS / "live_failure_suite").rglob("*.py"), TOOLS / "live_failure_stack.py"]
    assert set().union(*map(imported_tools, sources)) <= set(CODE_PATHS)
    assert all((TOOLS.parent / path).exists() for path in CODE_PATHS)
