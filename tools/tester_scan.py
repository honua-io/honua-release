#!/usr/bin/env python3
"""Find the workflows that can test a Honua server and that the release promise does not name.

  GH_TOKEN=... python3 tools/tester_scan.py

A workflow can test a server when it takes a server or a candidate as input, names the server image, runs a CITE suite or
scans an image, itself or through a workflow of its repository that it calls. The release promise names it as the
producer of a row, in `alsoTestedBy`, or in `notTesters` with a reason."""
from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import sys
from typing import Callable

import yaml

import rc_gate_window as window
import release_promise_v2 as promise

THIS_REPOSITORY = 'honua-io/honua-release'
OTHER_REPOSITORIES = ('honua-io/honua-server', 'honua-io/honua-sdk-js', 'honua-io/honua-sdk-dotnet', 'honua-io/honua-sdk-python')
SERVER_INPUT = re.compile(r'(server|candidate)_?(image|digest|ref|id|lock|sha)|platform_lock|(^|_)image(_digest|_ref|_revision)?$')
SIGNS = {'runs a CITE suite': re.compile(r'cite-[a-z0-9]|teamengine', re.I),
         'scans an image': re.compile(r'trivy|grype|docker scout', re.I),
         'names the server image': re.compile(r'honua-io/honua-server[:@]')}
CALLED = re.compile(r'uses:\s*[\'"]?\./\.github/workflows/([\w.-]+)')
Sources = dict[str, str]


def _triggers(source: str) -> dict:
    document = yaml.safe_load(source)
    found = document.get('on', document.get(True))
    return found if isinstance(found, dict) else dict.fromkeys([found] if isinstance(found, str) else found)


def _own_signs(source: str) -> set[str]:
    inputs = {name for trigger in _triggers(source).values() if isinstance(trigger, dict) for name in trigger.get('inputs') or {}}
    return {f'takes the input {name}' for name in inputs if SERVER_INPUT.search(name)} \
        | {sign for sign, pattern in SIGNS.items() if pattern.search(source)}


def signs(name: str, sources: Sources, seen: frozenset = frozenset()) -> set[str]:
    """Why a workflow can test a server, or nothing when it cannot."""
    if name in seen or name not in sources:
        return set()
    called = [signs(inner, sources, seen | {name}) for inner in CALLED.findall(sources[name])]
    return _own_signs(sources[name]).union(*called)


def named_workflows(contract: dict) -> set[tuple[str, str]]:
    found = {(item['repo'], item['workflow']) for item in contract['notTesters']}
    for producer in (row['producer'] for row in contract['rows']):
        found |= {(producer['repo'], workflow) for workflow in producer.get('workflows', ())}
        found |= {(item['repo'], item['workflow']) for listed in producer.get('alsoTestedBy', {}).values() for item in listed}
    return found


def unnamed_testers(contract: dict, workflows: dict[str, Sources]) -> list[str]:
    """The workflows that can test a server and that nobody named. One that only others call is judged by its callers."""
    named = named_workflows(contract)
    return [f'{repo} {name}: {", ".join(sorted(found))}' for repo, sources in workflows.items() for name in sorted(sources)
            if (repo, name) not in named and set(_triggers(sources[name])) != {'workflow_call'} and (found := signs(name, sources))]


def _local_sources() -> Sources:
    return {path.name: path.read_text(encoding='utf-8') for path in (promise.ROOT / '.github/workflows').glob('*.y*ml')}


def remote_sources(repository: str, read: Callable[[str], object]) -> Sources:
    """The workflow files on the trunk of a repository."""
    listed = read(f'{window.API}/repos/{repository}/contents/.github/workflows?ref=trunk')
    found = {item['name']: base64.b64decode(read(item['url'])['content']).decode()
             for item in listed if Path(item['name']).suffix in ('.yml', '.yaml')}
    if not found:
        raise ValueError(f'{repository} lists no workflow')
    return found


def main() -> int:
    token = os.environ['GH_TOKEN']
    workflows = {THIS_REPOSITORY: _local_sources()} | {
        repository: remote_sources(repository, lambda url: window._get(url, token)) for repository in OTHER_REPOSITORIES}
    unnamed = unnamed_testers(promise.load_contract(), workflows)
    print('\n'.join(unnamed))
    print(f'{len(unnamed)} of {sum(map(len, workflows.values()))} workflows can test a server and are not named in the release promise')
    return 1 if unnamed else 0


if __name__ == '__main__':
    sys.exit(main())
