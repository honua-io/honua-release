"""A correction of the soak counts only when a commit changed what the failed check runs before the soak that proves."""

from __future__ import annotations

import ast
from pathlib import Path
import subprocess

import pytest

from tools.live_failure_suite.soak.attribution import OWN_ACTIONS_CODE
from tools.live_failure_suite.soak.soak_code import CODE_PATHS, SoakCode

FAILED = "tools/live_failure_suite/a.py"
TOOLS = Path(__file__).resolve().parent


@pytest.fixture
def history(tmp_path):
    """Commits by name, from the red soak to the one that proves; and one on a branch of its own."""

    def git(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=a", "-c", "user.email=a@example.invalid",
                               *arguments], capture_output=True, text=True, check=False)

    def commit(path: str, content: str) -> str:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(content, encoding="utf-8")
        git("add", "."), git("commit", "-m", "x", "--no-gpg-sign")
        return git("rev-parse", "HEAD").stdout.strip()

    git("init", "-b", "trunk")
    commits = {"before": commit(FAILED, "x = 0"), "red": commit(FAILED, "x = 1"),
               "elsewhere": commit("README.md", "2"), "unrelated": commit("tools/live_failure_suite/b.py", "y = 1"),
               "comment": commit(FAILED, '"""Says more."""\n\n# why\nx  =  1'), "fix": commit(FAILED, "x = 3"),
               "proving": commit("README.md", "4")}
    git("checkout", "-b", "aside", commits["red"])
    return SoakCode(git), {**commits, "aside": commit(FAILED, "x = 5")}


@pytest.mark.parametrize("name, objection", [
    ("fix", ""), ("elsewhere", "did not change what"), ("unrelated", "did not change what"),
    ("comment", "did not change what"), ("before", "does not come after"),
    ("red", "does not come after"), ("aside", "did not run with")])
def test_only_a_change_of_what_the_failed_check_runs_between_the_two_soaks_is_a_correction(history, name, objection):
    code, commits = history
    found = code.why_no_correction(commits[name], (commits["red"], commits["proving"]), (FAILED,))
    assert objection in found and bool(found) is bool(objection)


def test_a_short_or_invented_commit_corrects_nothing(history):
    code, commits = history
    tested = commits["red"], commits["proving"]
    assert "not the full id" in code.why_no_correction(commits["fix"][:12], tested, (FAILED,))
    assert code.why_no_correction("0" * 40, tested, (FAILED,))


def test_the_digest_follows_the_soaks_code_and_nothing_else(history):
    code, commits = history
    digests = {name: code.digest(commit) for name, commit in commits.items()}
    assert digests["red"] == digests["elsewhere"] != digests["fix"] == digests["proving"]
    with pytest.raises(ValueError, match="cannot be read"):
        code.digest("0" * 40)


def test_a_change_of_one_module_of_the_failed_check_is_enough(history):
    code, commits = history
    tested = commits["red"], commits["proving"]
    assert not code.why_no_correction(commits["fix"], tested, ("tools/live_failure_suite/b.py", FAILED))


def test_a_check_whose_code_is_gone_cannot_have_been_corrected(history):
    code, commits = history
    with pytest.raises(ValueError, match="cannot be read"):
        code.why_no_correction(commits["fix"], (commits["red"], commits["proving"]), ("tools/gone.py",))


def imported_tools(source: Path) -> set[str]:
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module and not node.level}
    return {f"tools/{name.split('.')[0]}.py" for name in names if (TOOLS / f"{name.split('.')[0]}.py").exists()}


def test_every_tool_the_soak_uses_directly_is_part_of_its_code():
    sources = [*(TOOLS / "live_failure_suite").rglob("*.py"), TOOLS / "live_failure_stack.py"]
    assert set().union(*map(imported_tools, sources)) <= set(CODE_PATHS)
    assert all((TOOLS.parent / path).exists() for path in (*CODE_PATHS, *OWN_ACTIONS_CODE))
