"""The code that decides what a soak does and how it is judged, by what it holds and not by the commit it is at."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import subprocess
from typing import Callable

CODE_PATHS = (
    ".github/actions/gate-operator", ".github/actions/gate-roles", ".github/workflows/live-failure-suite.yml",
    "tools/live_failure_suite", "tools/live_failure_stack.py", "tools/live_failure_evidence.py",
    "tools/aws_refusals.py", "tools/gate_reservation.py", "tools/gate_stack_evidence.py", "tools/gate_stack_session.py",
    "tools/gate_stacks.py", "tools/launch_stack_aws.py", "tools/launch_stack_observations.py",
    "tools/native_ecs_attempt.py", "tools/reap_gate_stacks.py", "tools/runs_itself_install.py")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")


def run_git(*arguments: str) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[3]
    return subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True, check=False)


@dataclass(frozen=True)
class SoakCode:
    git: Callable[..., subprocess.CompletedProcess[str]] = run_git

    def digest(self, commit: str) -> str:
        listed = self.git("ls-tree", "-r", "--full-tree", commit, "--", *CODE_PATHS)
        if listed.returncode or not listed.stdout:
            raise ValueError(f"the soak's code at {commit} cannot be read")
        return hashlib.sha256(listed.stdout.encode()).hexdigest()

    def why_no_correction(self, commit: str, tested: tuple[str, str]) -> str:
        """Empty when the commit changed the soak's code after the red attempt and before the attempts that count."""
        red, proving = tested
        if not COMMIT_RE.fullmatch(commit):
            return f"{commit} is not the full id of a commit"
        if commit == red or not self._is_in(red, commit):
            return f"{commit} does not come after the red attempt's commit"
        if not self._is_in(commit, proving):
            return f"the soak that is to prove the image did not run with {commit}"
        if self.digest(commit) == self.digest(f"{commit}^"):
            return f"{commit} did not change the soak's code"
        return ""

    def _is_in(self, earlier: str, later: str) -> bool:
        return self.git("merge-base", "--is-ancestor", earlier, later).returncode == 0
