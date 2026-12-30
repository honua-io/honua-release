#!/usr/bin/env python3
"""Find the workflows that can test a Honua server and that the release promise does not name, and the jobs it names that are gone.

  GH_TOKEN=... python3 tools/tester_scan.py

A workflow can test a server when it names a server or a candidate in an input, a variable or a parameter, names the
server image, uses an action of honua-server, runs a CITE suite or scans an image, itself or through a workflow of its
repository that it calls. Spelling does not matter: `server-image`, `SERVER_IMAGE` and `serverImage` are the same name. The release promise names it as the
producer of a row, in `alsoTestedBy`, in `testersOfPlannedCases`, or in `notTesters` with a reason."""
from __future__ import annotations

import base64
from fnmatch import fnmatchcase
import os
from pathlib import Path
import re
import sys
from typing import Callable

import yaml

from attempt_rule import ReadJson, jobs_of
import other_testers
import planned_testers
import rc_gate_window as window
import release_promise_v2 as promise

THIS_REPOSITORY = 'honua-io/honua-release'
OTHER_REPOSITORIES = ('honua-io/honua-server', 'honua-io/honua-sdk-js', 'honua-io/honua-sdk-dotnet', 'honua-io/honua-sdk-python')
SERVER_NAME = re.compile(r'(^|_)(server|candidate)(_(\w+_)?)?(image|digest|ref|id|lock|sha|source|commit|revision|tag|version)(_|$)|platform_lock')
IMAGE_INPUT = re.compile(r'(^|_)image(_|$)')
SIGNS = {'runs a CITE suite': re.compile(r'(^|_)cite(_|$)|team_?engine'),
         'scans an image': re.compile(r'(^|_)(trivy|grype|docker_scout)(_|$)')}
REFERENCES = {'names the server image': re.compile(r'ghcr\.io/[^\n\'"]{0,80}?/honua[-_]server|honua-io/honua[-_]server[:@]'
                                                      r'|image\w*:\s*[\'"]?honua-io/honua-server', re.I),
              'uses an action of honua-server': re.compile(r'honua-io/honua-server/\.github/', re.I)}
OWN_REPOSITORY = re.compile(r'\$\{\{\s*github\.repository\s*\}\}')
EXPRESSION = re.compile(r'\$\{\{.*?\}\}')
CALLED = re.compile(r'uses:\s*[\'"]?\./\.github/workflows/([\w.-]+)')
Sources = dict[str, str]


def _triggers(source: str) -> dict:
    document = yaml.safe_load(source)
    found = document.get('on', document.get(True))
    return found if isinstance(found, dict) else dict.fromkeys([found] if isinstance(found, str) else found)


def _plain(text: str) -> str:
    """The words of a text in lower case with `_` between them, so every spelling of a name reads the same."""
    return re.sub(r'[^a-z0-9]+', '_', re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', text).lower())


def _keys_under(node: object, parents: tuple[str, ...]) -> set[str]:
    """The keys of every mapping that one of these keys holds, at any depth."""
    if isinstance(node, list):
        return set().union(*(_keys_under(item, parents) for item in node))
    if not isinstance(node, dict):
        return set()
    own = {str(key) for parent in parents if isinstance(node.get(parent), dict) for key in node[parent]}
    return own.union(*(_keys_under(value, parents) for value in node.values()))


def _own_signs(source: str) -> set[str]:
    inputs = _keys_under(_triggers(source), ('inputs',))
    names = inputs | _keys_under(yaml.safe_load(source), ('env', 'with'))
    plain = _plain(source)
    return {f'takes the input {name}' for name in inputs if IMAGE_INPUT.search(_plain(name))} \
        | {f'{"takes the input" if name in inputs else "sets"} {name}' for name in names if SERVER_NAME.search(_plain(name))} \
        | {sign for sign, pattern in SIGNS.items() if pattern.search(plain)} \
        | {sign for sign, pattern in REFERENCES.items() if pattern.search(source)}


def signs(name: str, sources: Sources, seen: frozenset = frozenset()) -> set[str]:
    """Why a workflow can test a server, or nothing when it cannot."""
    if name in seen or name not in sources:
        return set()
    called = [signs(inner, sources, seen | {name}) for inner in CALLED.findall(sources[name])]
    return _own_signs(sources[name]).union(*called)


def named_workflows(contract: dict) -> set[tuple[str, str]]:
    found = {(item['repo'], item['workflow']) for name in ('notTesters', planned_testers.FIELD) for item in contract[name]}
    for producer in (row['producer'] for row in contract['rows']):
        found |= {(producer['repo'], workflow) for workflow in producer.get('workflows', ())}
        found |= {(item['repo'], item['workflow']) for listed in producer.get('alsoTestedBy', {}).values() for item in listed}
    return found


def unnamed_testers(contract: dict, workflows: dict[str, Sources]) -> list[str]:
    """The workflows that can test a server and that nobody named. One that only others call is judged by its callers."""
    named = named_workflows(contract)
    return [f'{repo} {name}: {", ".join(sorted(found))}' for repo, sources in workflows.items() for name in sorted(sources)
            if (repo, name) not in named and set(_triggers(sources[name])) != {'workflow_call'} and (found := signs(name, sources))]


def _declared_jobs(name: str, sources: Sources) -> list[str]:
    """The job names in a workflow file, with those of the workflows it calls. A value filled in at run time matches anything."""
    found = []
    for key, job in (yaml.safe_load(sources.get(name, '{}')).get('jobs') or {}).items():
        own = EXPRESSION.sub('*', str(job.get('name', key)))
        called = CALLED.search(f'uses: {job.get("uses", "")}')
        found += [own, *(f'{own} / {inner}' for inner in (_declared_jobs(called[1], sources) if called else ()))]
    return [declared for declared in found if not declared.startswith('*')]


def _is_known(job: str, ran: list[str], declared: list[str]) -> bool:
    judged = other_testers.Tester(None, (job,)).is_judged
    return any(map(judged, ran)) or any(fnmatchcase(job, pattern) or judged(pattern) for pattern in declared)


def _jobs_of_latest_run(repo: str, workflow: str, read: ReadJson) -> list[str]:
    runs = read(f'{window.API}/repos/{repo}/actions/workflows/{workflow}/runs?status=completed&per_page=1')['workflow_runs']
    return [job['name'] for run in runs for job in jobs_of(f'{window.API}/repos/{repo}/actions/runs/{run["id"]}', read)]


def renamed_jobs(contract: dict, workflows: dict[str, Sources], read: ReadJson) -> list[str]:
    """The listed jobs that neither the latest run nor the file of their workflow has. Their failures would no longer count.

    A run can leave a job out, so the file decides about a job that the run does not list."""
    listed = {(other['repo'], other['workflow'], job) for row in contract['rows'] for others in row['producer'].get('alsoTestedBy', {}).values()
              for other in others for job in other.get('jobs', ())}
    found = []
    for repo, workflow in sorted({(repo, workflow) for repo, workflow, _ in listed}):
        ran, declared = _jobs_of_latest_run(repo, workflow, read), _declared_jobs(workflow, workflows[repo])
        found += [f'{repo} {workflow}: no job is named "{job}" any more, so its failures do not count'
                  for job in sorted(job for *place, job in listed if tuple(place) == (repo, workflow)) if not _is_known(job, ran, declared)]
    return found


def _local_sources() -> Sources:
    return {path.name: path.read_text(encoding='utf-8') for path in (promise.ROOT / '.github/workflows').glob('*.y*ml')}


def remote_sources(repository: str, read: Callable[[str], object]) -> Sources:
    """The workflow files on the trunk of a repository."""
    listed = read(f'{window.API}/repos/{repository}/contents/.github/workflows?ref=trunk')
    found = {item['name']: OWN_REPOSITORY.sub(repository, base64.b64decode(read(item['url'])['content']).decode())
             for item in listed if Path(item['name']).suffix in ('.yml', '.yaml')}
    if not found:
        raise ValueError(f'{repository} lists no workflow')
    return found


def main() -> int:
    token = os.environ['GH_TOKEN']
    workflows = {THIS_REPOSITORY: _local_sources()} | {
        repository: remote_sources(repository, lambda url: window._get(url, token)) for repository in OTHER_REPOSITORIES}
    contract = promise.load_contract()
    unnamed, renamed = unnamed_testers(contract, workflows), renamed_jobs(contract, workflows, lambda url: window._get(url, token))
    print('\n'.join([*unnamed, *renamed]))
    print(f'{len(unnamed)} of {sum(map(len, workflows.values()))} workflows can test a server and are not named in the release promise')
    print(f'{len(renamed)} listed jobs no longer exist')
    return 1 if unnamed or renamed else 0


if __name__ == '__main__':
    sys.exit(main())
