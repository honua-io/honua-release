"""The files of this repository that a gate workflow runs, and which of them a commit changed."""
from __future__ import annotations

import ast
from pathlib import Path, PurePosixPath
import re
import subprocess

CODE_SUFFIXES = ('.py', '.sh', '.yml', '.yaml', '.js', '.mjs', '.ts')
MODULE_ROOTS = ('', 'tools/', 'certification/', 'e2e/')
NAMED_PATH = re.compile(r'(?<![\w/-])(?:\./)?((?:\.github/actions|tools|certification|e2e|scripts)/[\w./-]*\w)')
CALLED_WORKFLOW = re.compile(r'uses:\s*\./(\.github/workflows/[\w.-]+)')


class Tree:
    """The files of one commit, by path."""

    def __init__(self, root: Path, commit: str):
        self._root = root
        listing = self._git('ls-tree', '-r', '-z', commit).decode().split('\0')
        entries = (line.split('\t', 1) for line in listing if line)
        self.blobs = {path: described.split()[2] for described, path in entries}

    def _git(self, *arguments: str) -> bytes:
        return subprocess.run(['git', '-C', str(self._root), *arguments], capture_output=True, check=True).stdout

    def text(self, path: str) -> str:
        return self._git('cat-file', 'blob', self.blobs[path]).decode('utf-8', 'replace')


def _is_code(path: str) -> bool:
    return path.endswith(CODE_SUFFIXES) and not PurePosixPath(path).name.startswith('test_')


def _named_files(text: str, tree: Tree) -> set[str]:
    code = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))
    named = {*NAMED_PATH.findall(code), *CALLED_WORKFLOW.findall(code)}
    actions = tuple(f'{path}/' for path in named if path.startswith('.github/actions/'))
    return {path for path in named if path in tree.blobs} | {path for path in tree.blobs if path.startswith(actions)}


def _imported_modules(source: str) -> set[str]:
    try:
        nodes = list(ast.walk(ast.parse(source)))
    except SyntaxError:
        return set()
    plain = {alias.name for node in nodes if isinstance(node, ast.Import) for alias in node.names}
    pairs = [(node.module, alias.name) for node in nodes if isinstance(node, ast.ImportFrom) and node.module
             for alias in node.names]
    return plain | {module for module, _ in pairs} | {f'{module}.{name}' for module, name in pairs}


def _imported_files(path: str, source: str, tree: Tree) -> set[str]:
    beside = f'{PurePosixPath(path).parent}/'
    stems = {root + module.replace('.', '/') for module in _imported_modules(source) for root in (*MODULE_ROOTS, beside)}
    return {file for stem in stems for file in (f'{stem}.py', f'{stem}/__init__.py') if file in tree.blobs}


def code_of(workflow: str, tree: Tree) -> dict[str, str]:
    """Every code file the workflow reaches through the paths it names and the modules those import, with its blob."""
    found: set[str] = set()
    waiting = [workflow] if workflow in tree.blobs else []
    while waiting:
        path = waiting.pop()
        if path in found:
            continue
        found.add(path)
        text = tree.text(path)
        reached = _imported_files(path, text, tree) if path.endswith('.py') else _named_files(text, tree)
        waiting += [file for file in reached - found if _is_code(file)]
    return {path: tree.blobs[path] for path in found}


def changed_code(root: Path, workflow: str, commit: str) -> list[str]:
    """The files of the workflow's own code that differ between the commit and its first parent."""
    before, after = (code_of(workflow, Tree(root, revision)) for revision in (f'{commit}^', commit))
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
