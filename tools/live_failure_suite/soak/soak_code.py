"""The code that decides what a soak does and how it is judged, by what it holds and not by the commit it is at."""

from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
from typing import Callable

CODE_PATHS = (
    ".github/actions/gate-operator", ".github/actions/gate-roles", ".github/workflows/live-failure-suite.yml",
    "tools/live_failure_suite", "tools/live_failure_stack.py", "tools/live_failure_evidence.py",
    "tools/aws_refusals.py", "tools/cfn_template.py", "tools/gate_reservation.py", "tools/gate_run_status.py",
    "tools/gate_stack_evidence.py", "tools/gate_stack_protection.py",
    "tools/gate_stack_session.py", "tools/gate_stacks.py", "tools/image_platforms.py", "tools/launch_stack_aws.py",
    "tools/launch_stack_observations.py", "tools/native_ecs_attempt.py", "tools/reap_gate_stacks.py",
    "tools/runs_itself_install.py")


def run_git(*arguments: str) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[3]
    return subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True, check=False)


def digest_of_code(commit: str, git: Callable[..., subprocess.CompletedProcess[str]] = run_git) -> str:
    listed = git("ls-tree", "-r", "--full-tree", commit, "--", *CODE_PATHS)
    if listed.returncode or not listed.stdout:
        raise ValueError(f"the soak's code at {commit} cannot be read")
    return hashlib.sha256(listed.stdout.encode()).hexdigest()
