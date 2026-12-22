"""The MCP driver counts a critical tool as callable only when the server answered with a JSON-RPC result."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "e2e/drivers/mcp/run.sh"
START, END = 'call_results="[]"\n', '[ "$non_error_ok" = true ] ||'
READ_ONLY = "honua_list_layers"
CRITICAL = "honua_critical"


def _tool_call_section() -> str:
    text = DRIVER.read_text(encoding="utf-8")
    start = text.index(START)
    return text[start:text.index("\n", text.index(END, start))]


def _failures(tmp_path: Path, tool: str, response: tuple[str, str]) -> str:
    """Run the driver's own tools/call loop with one tool's (status, body) replaced; other calls succeed."""
    code, body = response
    expected = tmp_path / "expected.json"
    expected.write_text(json.dumps({"criticalTools": [CRITICAL]}), encoding="utf-8")
    script = f'''source "{ROOT}/e2e/harness/lib/common.sh"
rpc() {{
  HTTP_CODE=200; HTTP_BODY="$ANSWER"
  if [ "$(jq -r .name <<<"$2")" = "$TOOL" ]; then HTTP_CODE="$CODE"; HTTP_BODY="$BODY"; fi
}}
note_failure() {{ echo "FAILURE: $1"; }}
{_tool_call_section()}
echo finished
'''
    env = {**os.environ, "E2E_OUT": str(tmp_path / "out"), "EXPECTED": str(expected), "TOOL": tool, "CODE": code,
           "BODY": body, "ANSWER": _result(isError=False)}
    done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True)
    assert done.stdout.rstrip().endswith("finished")
    return done.stdout.removesuffix("finished\n")


def _result(**fields) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "x"}], **fields}})


@pytest.mark.parametrize("tool", [CRITICAL, READ_ONLY])
@pytest.mark.parametrize("response", [
    ("200", ""),
    ("502", "<html>502</html>"),
    ("200", "<html>sign in</html>"),
    ("500", '{"title": "Internal Server Error", "status": 500}'),
    ("200", '{"title": "Internal Server Error", "status": 500}'),
    ("200", "[]"),
    ("200", '{"jsonrpc": "2.0", "id": 1}'),
    ("200", '{"jsonrpc": "2.0", "id": 1, "result": {}}'),
    ("200", '{"jsonrpc": "2.0", "id": 1, "error": {"code": -32603}}'),
    ("200", '{"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "x"}}'),
    ("200", '{"jsonrpc": "2.0", "id": 2, "result": {"content": []}}'),
    ("200", '{"jsonrpc": "2.0", "result": {"content": []}}'),
    ("200", '{"jsonrpc": "2.0", "id": 1, "result": {"content": []}} trailing'),
    ("200", '{"jsonrpc": "2.0", "id": 1, "result": {"content": []}}{}'),
    ("000", ""),
    ("500", _result(isError=False)),
])
def test_a_response_that_is_not_a_tool_result_fails_the_scenario(tmp_path, tool, response):
    assert "did not answer tools/call" in _failures(tmp_path, tool, response)


@pytest.mark.parametrize("tool", [CRITICAL, READ_ONLY])
@pytest.mark.parametrize("fields", [{"isError": False}, {}])
def test_a_tool_result_passes(tmp_path, tool, fields):
    assert _failures(tmp_path, tool, ("200", _result(**fields))) == ""


def test_a_tool_error_is_an_answer_from_a_critical_tool_but_not_from_a_read_only_one(tmp_path):
    assert _failures(tmp_path, CRITICAL, ("200", _result(isError=True))) == ""
    assert "tool-error" in _failures(tmp_path, READ_ONLY, ("200", _result(isError=True)))
