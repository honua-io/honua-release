"""A job that runs a Python file must install the packages the file imports, also those imported through other files.

Imports inside a function are not read: such a file can run without the package."""
from __future__ import annotations

import ast
from functools import cache
from pathlib import Path
import re
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
PYTHON_FILE = re.compile(r'(?<![\w/.}-])(?:\./|\$\{?GITHUB_WORKSPACE\}?/)?((?:tools|e2e|certification)/[\w/-]+\.py)')
INSTALL = re.compile(r'\bpip3? install\b(?:\\\n|[^\n])*')
REQUIREMENTS = re.compile(r'-r\s+([\w/.-]+)')
DISTRIBUTIONS = {'yaml': 'pyyaml', 'referencing': 'jsonschema'}     # jsonschema always brings referencing along
MODULES_OF_ANOTHER_CHECKOUT = {'run_governed_source_inputs'}


def _imported_at_start(body: list[ast.stmt]) -> set[str]:
    found = set()
    for node in body:
        if isinstance(node, ast.Import):
            found |= {alias.name.split('.')[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module.split('.')[0])
    return found


@cache
def _own_modules() -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}
    for folder in ('tools', 'e2e', 'certification', 'mcp'):
        for path in sorted((ROOT / folder).rglob('*.py')):
            found.setdefault(path.stem, []).append(path)
    return found


@cache
def _reached(path: Path) -> frozenset[str]:
    """The third-party packages that `path` and the files of this repository it imports need to start."""
    needed, open_files, seen = set(), [path], set()
    while open_files:
        if (current := open_files.pop()) in seen:
            continue
        seen.add(current)
        for name in _imported_at_start(ast.parse(current.read_text(encoding='utf-8')).body) - sys.stdlib_module_names - MODULES_OF_ANOTHER_CHECKOUT:
            nearby = [path for folder in (current.parent, ROOT / 'tools') if (path := folder / f'{name}.py').is_file()]
            if files := nearby or _own_modules().get(name):
                open_files += files[:1]
            elif not any((folder / name).is_dir() for folder in (current.parent, ROOT / 'tools', ROOT)):
                needed.add(name)
    return frozenset(needed)


def _installed(script: str) -> str:
    commands = ' '.join(INSTALL.findall(script))
    listed = [ROOT / name for name in REQUIREMENTS.findall(commands)]
    return ' '.join([commands, *(path.read_text(encoding='utf-8') for path in listed if path.is_file())]).lower()


def installs(step: dict, *packages: str) -> bool:
    words = set(re.findall(r'[\w-]+', _installed(str(step.get('run', '')))))
    return words >= set(packages)


def missing_packages(job: dict) -> dict[str, list[str]]:
    script = '\n'.join(str(step.get('run', '')) for step in job.get('steps', []))
    installed = _installed(script)
    files = sorted({name for name in PYTHON_FILE.findall(script) if (ROOT / name).is_file()})
    missing = {name: sorted(package for package in _reached(ROOT / name)
                            if not re.search(rf'(?<![\w-]){re.escape(DISTRIBUTIONS.get(package, package))}(?![\w-])', installed)) for name in files}
    return {name: packages for name, packages in missing.items() if packages}


@pytest.mark.parametrize('workflow', sorted(WORKFLOWS.glob('*.yml')), ids=lambda path: path.name)
def test_every_job_installs_what_its_scripts_import(workflow):
    jobs = yaml.safe_load(workflow.read_text(encoding='utf-8')).get('jobs', {})
    assert {name: missing for name, job in jobs.items() if (missing := missing_packages(job))} == {}


@pytest.mark.parametrize(('install', 'missing'), [
    ('python -m pip install PyYAML', ['jsonschema']), ('pip install --quiet \\\n  pyyaml "jsonschema>=4.23"', []),
    ('python -m pip install -r tools/requirements-validation.txt', []), ('echo pyyaml jsonschema', ['jsonschema', 'yaml'])])
def test_a_package_imported_through_another_file_must_be_installed(install, missing):
    job = {'steps': [{'run': install}, {'run': 'python3 tools/source_facts.py check'}]}
    assert missing_packages(job).get('tools/source_facts.py', []) == missing
