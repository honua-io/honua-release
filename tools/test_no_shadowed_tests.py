"""Python keeps only the last definition of a name, so a test defined twice runs once and nothing says so."""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_ROOTS = ("tools", "e2e", "certification")
TEST_PATTERNS = ("test_*.py", "*_test.py")


def repeated_tests(source: str) -> list[str]:
    """Names of tests that a later one in the same module or class replaces."""
    tree = ast.parse(source)
    scopes = [tree, *(node for node in ast.walk(tree) if isinstance(node, ast.ClassDef))]
    names = Counter((id(scope), node.name) for scope in scopes for node in scope.body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"))
    return sorted(name for (_, name), count in names.items() if count > 1)


def test_no_test_is_replaced_by_another_of_the_same_name():
    files = {path for root in TEST_ROOTS for pattern in TEST_PATTERNS for path in (ROOT / root).rglob(pattern)}
    assert len(files) > 100
    assert {str(path.relative_to(ROOT)): repeated for path in sorted(files)
            if (repeated := repeated_tests(path.read_text(encoding="utf-8")))} == {}


def test_a_repeated_name_is_found_in_a_module_and_in_a_class():
    assert repeated_tests("def test_a(): pass\ndef test_a(): pass\nclass T:\n def test_a(self): pass\n") == ["test_a"]
    assert repeated_tests("class T:\n def test_b(self): pass\n def test_b(self): pass\n") == ["test_b"]
    assert repeated_tests("def test_a(): pass\nclass T:\n def test_a(self): pass\n") == []
