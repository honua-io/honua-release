#!/usr/bin/env python3
"""Tests for check_workflow_pipes.py."""

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

CHECKER = Path(__file__).with_name("check_workflow_pipes.py")
SPEC = importlib.util.spec_from_file_location("check_workflow_pipes", CHECKER)
pipes = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pipes)


def workflow(run, **step):
    return {"jobs": {"check": {"runs-on": "ubuntu-latest", "steps": [{"name": "Check", "run": run, **step}]}}}


class UnguardedPipeTests(unittest.TestCase):
    def assert_refused(self, definition):
        self.assertEqual([("check", "Check")], list(pipes.unguarded_steps(definition)))

    def assert_accepted(self, definition):
        self.assertEqual([], list(pipes.unguarded_steps(definition)))

    def test_a_pipe_in_the_default_shell_is_refused(self):
        for run in ("verify | tee log", "verify \\\n  | tee log", "verify |& tee log",
                    'count="$(verify | wc -l)"', "if verify | grep -q ok; then echo ok; fi",
                    "verify | tee log || true", "verify <<'EOF' | tee log\ntext\nEOF", "x=$((1<<4))\nverify | tee log",
                    "cat <<'END-X'\ntext\nEND-X\nverify | tee log",
                    '{\n  echo "body<<EOF"\n  cat body\n  echo "EOF"\n} >> "$GITHUB_OUTPUT"\nverify | tee log'):
            with self.subTest(run=run):
                self.assert_refused(workflow(run))

    def test_a_shell_with_pipefail_is_accepted(self):
        self.assert_accepted(workflow("verify | tee log", shell="bash"))
        self.assert_accepted(workflow("verify | tee log", shell="bash -eo pipefail {0}"))
        for level in ("workflow", "job"):
            definition = workflow("verify | tee log")
            (definition if level == "workflow" else definition["jobs"]["check"])["defaults"] = {"run": {"shell": "bash"}}
            with self.subTest(level=level):
                self.assert_accepted(definition)

    def test_an_explicit_shell_without_pipefail_is_refused(self):
        self.assert_refused(workflow("verify | tee log", shell="bash -e {0}"))
        self.assert_refused(workflow("verify | tee log", shell="sh"))
        self.assert_refused(workflow("verify | tee log", shell="/bin/bash -e {0}"))

    def test_pipefail_protects_only_the_pipes_after_it(self):
        for guard in ("set -o pipefail", "set -euo pipefail", "set -e -o pipefail", "set -o errexit -o pipefail"):
            with self.subTest(guard=guard):
                self.assert_accepted(workflow(f"{guard}\nverify | tee log"))
        self.assert_refused(workflow("verify | tee log\nset -o pipefail"))
        self.assert_refused(workflow("# set -o pipefail\nverify | tee log"))

    def test_a_bar_that_is_not_a_pipe_is_accepted(self):
        for run in ("verify || exit 1", "jq '.a | .b' file", "dotnet test --filter 'A|B'", "echo ok # a | b",
                    '[[ "$x" =~ ^(a|b)$ ]]', 'case "$x" in\n  a|b) echo ok ;;\nesac', "python3 - <<'PY'\nx = 1 | 2\nPY",
                    "echo '${{ a || b }}'", "echo text >| file"):
            with self.subTest(run=run):
                self.assert_accepted(workflow(run))

    def test_a_composite_action_step_is_checked(self):
        step = {"name": "Check", "run": "verify | tee log", "shell": "sh"}
        self.assertEqual([("action", "Check")], list(pipes.unguarded_steps({"runs": {"steps": [step]}})))

    def test_the_command_names_the_step_and_fails(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / ".github/workflows"
            directory.mkdir(parents=True)
            (directory / "fixture.yml").write_text(yaml.safe_dump(workflow("verify | tee log")))
            result = subprocess.run(["python3", str(CHECKER), root], capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertIn("fixture.yml: check: Check", result.stdout)


if __name__ == "__main__":
    unittest.main()
