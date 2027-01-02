"""No code addresses /mcp or creates an API key except through agent_key and the sessions that check with it."""
from __future__ import annotations

import ast
from collections.abc import Iterator
import json
from pathlib import Path
import re
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
ACCEPTED = json.loads((Path(__file__).parent / 'mcp_request_sites.v1.json').read_text(encoding='utf-8'))
SELF_TEST = re.compile(r'(?:^|/)(?:test_[^/]*\.py|[^/]*_test\.py|[^/]*\.test\.mjs|tests/.*)$')
# The live round is named like a self-test, but it sends its requests to an installed stack.
LIVE_ROUND = re.compile(r'^e2e/live-round/test_(?!live_stack\.py)')
SCANNED = ('*.py', '*.sh', '*.mjs', '*.js', '*.yml')
COMMENT = {'.py': '#', '.sh': '#', '.yml': '#', '.mjs': '//', '.js': '//'}
# Each of these refuses a credential that agent_key has not admitted.
CHECKED_OPENER = re.compile(r'\b(?:McpProxySession|HttpSession|capture_setup_view)\(')
CHECKOUT_FOLDERS = r'(?<!RUNNER_TEMP)(?<!WORK)(?<!TEMP/mcp)'
MCP = re.compile(CHECKOUT_FOLDERS + r'''(?<!removesuffix\(['"])/mcp(?=/?(?:['"`?{$\s\\]|$))|\[['"]endpoints['"]\]\[['"]mcp['"]\]|urljoin\(.*\bmcp\b''')
KEY_CREATION = re.compile(r'''^(?=.*(?:\bPOST\b|\bpost\(|api_post|request\())(?!.*(?:\bGET\b|[=!]=)).*(?:/api-keys/?['"]|\bAPI_KEYS\w*(?!\w|\}/))(?!\s*\+\s*[a-z])''')

CALLERS_WORD = re.compile(r'\badmit_granted_key\(')


def test_every_line_that_addresses_mcp_is_a_known_one():
    assert sites(MCP) == accepted('mcp')


def test_every_line_that_creates_an_api_key_is_a_known_one():
    assert sites(KEY_CREATION) == accepted('apiKeyCreation')


def test_every_line_that_trusts_the_callers_word_for_a_key_is_a_known_one():
    assert sites(CALLERS_WORD) == accepted('callersWord')


def test_every_known_line_says_why_it_is_safe():
    assert all(entry['why'] for kind in ACCEPTED for entry in ACCEPTED[kind])


@pytest.mark.parametrize('line', [
    'requests.post(f"{base}/mcp", headers={"X-API-Key": admin_key}, json=call)',
    "requests.post(base + '/mcp', json=call)", 'client.call("POST", "/mcp/", call)',
    'session.post(urljoin(base, "mcp"))', 'url = target["endpoints"]["mcp"]', 'stack.post("/mcp", key=stack.api_key)'])
def test_a_new_request_to_mcp_is_found(line):
    assert found(MCP, 'tools/new_tool.py', f'def call():\n    {line}\n') == {('tools/new_tool.py', line)}


@pytest.mark.parametrize('line', [
    "api.request('POST', '/api/v1/admin/api-keys', {'permissions': ['agent']})",
    'requests.post(f"{base}/api/v1/admin/api-keys/", json=body)', "admin.json('POST', API_KEYS, body)"])
def test_a_new_api_key_creation_is_found(line):
    assert found(KEY_CREATION, 'tools/new_tool.py', line) == {('tools/new_tool.py', line)}


def test_a_shell_request_is_found_and_prose_is_not():
    assert found(MCP, 'new.sh', '# send to /mcp here\ncurl -d @call.json $BASE/mcp\n') == {('new.sh', 'curl -d @call.json $BASE/mcp')}
    assert found(MCP, 'tools/new_tool.py', '"""POST /mcp """\nraise Error("POST /mcp-extra refused")\n') == set()


def test_a_document_that_opens_mcp_never_gets_the_operator_key():
    for path in (ROOT / 'certification/executable-docs/vars').glob('*.json'):
        text = path.read_text(encoding='utf-8')
        if 'candidate.mcpUrl' in text:
            assert 'candidate.apiKey' not in text and 'candidate.adminPassword' not in text, path.name


def accepted(kind: str) -> set[tuple[str, str]]:
    return {(entry['file'], line) for entry in ACCEPTED[kind] for line in entry['lines']}


def sites(pattern: re.Pattern) -> set[tuple[str, str]]:
    tracked = subprocess.run(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '--', *SCANNED],
                             cwd=ROOT, check=True, capture_output=True, text=True).stdout.splitlines()
    paths = [path for path in tracked if (ROOT / path).is_file() and path != 'tools/agent_key.py'
             and (LIVE_ROUND.search(path) or not SELF_TEST.search(path))]
    return set().union(*(found(pattern, path, (ROOT / path).read_text(encoding='utf-8', errors='replace')) for path in paths))


def found(pattern: re.Pattern, path: str, text: str) -> set[tuple[str, str]]:
    return {(path, line.strip()) for line in code_lines(path, text)
            if pattern.search(line) and not CHECKED_OPENER.search(line)}


def code_lines(path: str, text: str) -> Iterator[str]:
    skipped = docstring_lines(text) if path.endswith('.py') and pattern_may_match(text) else set()
    marker = COMMENT[Path(path).suffix]
    return (line for number, line in enumerate(text.splitlines(), 1)
            if number not in skipped and not line.lstrip().startswith((marker, '* ', '/*')))


def pattern_may_match(text: str) -> bool:
    return 'mcp' in text or '/api-keys' in text or 'admit_granted_key' in text


def docstring_lines(text: str) -> set[int]:
    skipped: set[int] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            skipped.update(range(node.lineno, node.end_lineno + 1))
    return skipped
