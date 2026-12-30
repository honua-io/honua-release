"""Asks one fixed model what a text means, with one fixed prompt. Everything after the reading is plain code.

The model never sees the arm or the expected reading. Without a usable reading the trial has no score.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
from typing import Protocol

from agent_cli_sessions import cli_environment

READER_MODEL = 'claude-opus-5-6'  # Stays when the model under test changes.
READING_TIMEOUT_SECONDS = 180
ATTEMPTS = 2
EFFORT = 'low'  # The CLI has no temperature setting.


class ReadingError(RuntimeError):
    """There is no usable reading, so the trial cannot be scored."""


class Reader(Protocol):
    def read(self, prompt: str, schema: dict, payload: dict) -> dict: ...


class ModelReader:
    def read(self, prompt: str, schema: dict, payload: dict) -> dict:
        problem = ''
        for _ in range(ATTEMPTS):
            try:
                completed = self._run(prompt, schema, json.dumps(payload, ensure_ascii=False))
            except subprocess.TimeoutExpired:  # The campaign would take it for a timeout of the agent.
                problem = f'no answer within {READING_TIMEOUT_SECONDS} seconds'
                continue
            problem = (completed.stderr or completed.stdout)[-300:]
            try:
                reading = json.loads(completed.stdout)['structured_output']
            except (ValueError, KeyError, TypeError):
                continue
            if isinstance(reading, dict) and set(schema['required']) <= set(reading):
                return reading
        raise ReadingError(f'no usable reading: {problem}')

    @staticmethod
    def _run(prompt: str, schema: dict, payload: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix='ai-journey-reader-') as home:
            environment = cli_environment(Path(home), 'claude-cli')
            environment['PATH'] = f'{Path.home() / ".local/bin"}:{environment["PATH"]}'
            return subprocess.run(
                ['claude', '-p', '--model', READER_MODEL, '--effort', EFFORT, '--system-prompt', prompt, '--tools', '',
                 '--setting-sources', '', '--strict-mcp-config', '--no-session-persistence', '--output-format', 'json',
                 '--json-schema', json.dumps(schema)],
                input=payload, env=environment, cwd=home, capture_output=True, text=True,
                timeout=READING_TIMEOUT_SECONDS)
