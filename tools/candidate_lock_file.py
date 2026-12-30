#!/usr/bin/env python3
"""Write or verify candidate-lock.json, the one file that says what a release candidate is.

Every value is read from one trunk commit of this repository, so verifying a lock means deriving it again from
the commit it names and refusing any difference. Nothing is built, resolved from a registry or typed by hand.

  python3 tools/candidate_lock_file.py write --out candidate-lock.json
  python3 tools/candidate_lock_file.py verify --lock candidate-lock.json --out candidate-lock
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import jsonschema
import yaml

from installer_package import published_package
from kept_gate_receipt import ensure_lock
from generate_platform_lock import decision_overrides_path
from release_promise_v2 import Candidate

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_FILE = ROOT / 'schemas/candidate-lock.v1.schema.json'
SCHEMA = 'honua.candidate-lock/v1'
REPOSITORY = 'honua-io/honua-release'
MANIFEST, MATRIX = 'platform-manifest.yaml', 'compatibility-matrix.yaml'
GATE_PLAN = 'certification/release-gates.v1.json'
RELEASE_PROMISE = 'certification/release-promise.v2.json'
LOCKED_COMPONENTS = ('honua-server', 'honua-console', 'geospatial-mcp', 'geospatial-grpc',
                     'honua-sdk-js', 'honua-sdk-python', 'honua-sdk-dotnet')
COMMIT = re.compile(r'[0-9a-f]{40}')
RELEASE_TAG = re.compile(r'(?:honua-)?\d{4}\.\d+(?:\.\d+)?(?:-rc\.\d+)?')
FIRST_UPGRADABLE_RELEASE = '2026.1-rc.3'
RELEASES_WITHOUT_AN_UPGRADE = ('2026.1-rc.1', '2026.1-rc.2', FIRST_UPGRADABLE_RELEASE)
LOCK_NAME, PLATFORM_LOCK_NAME = 'candidate-lock.json', 'platform-lock.json'


class LockError(ValueError):
    """The lock cannot be written, or is not the lock its own source commit derives."""


@dataclass(frozen=True)
class ReleaseRepository:
    root: Path = ROOT
    trunk: str = 'refs/remotes/origin/trunk'

    def git(self, *arguments: str) -> bytes:
        done = subprocess.run(['git', '-C', str(self.root), *arguments], capture_output=True)
        if done.returncode != 0:
            raise LockError(f'git {arguments[0]} failed: {done.stderr.decode("utf-8", "replace").strip()[:200]}')
        return done.stdout

    def commit(self, name: str) -> str:
        return self.git('rev-parse', '--verify', f'{name}^{{commit}}').decode().strip()

    def require_on_trunk(self, commit: str) -> None:
        if not COMMIT.fullmatch(commit):
            raise LockError('the source commit must be a full commit SHA')
        try:
            self.git('merge-base', '--is-ancestor', commit, self.trunk)
        except LockError as error:
            raise LockError(f'source commit {commit} is not on {self.trunk}') from error

    def file(self, commit: str, path: str) -> bytes:
        return self.git('show', f'{commit}:{path}')

    def is_upgradable_release(self, tag: str) -> bool:
        """Whether `tag` is the first release with a supported upgrade path, or a later one."""
        first = {FIRST_UPGRADABLE_RELEASE, f'honua-{FIRST_UPGRADABLE_RELEASE}'}
        return not first.isdisjoint(self.git('tag', '--merged', f'refs/tags/{tag}').decode().split())

    def newest_release_tag(self, commit: str) -> str:
        """The newest release tagged on an ancestor of `commit`; a tag on `commit` itself is this candidate's own.

        Releases are ordered by ancestry, because an early release may carry a higher version.
        """
        tags = [tag for tag in self.git('tag', '--merged', commit).decode().split() if RELEASE_TAG.fullmatch(tag)]
        tagged = {tag: self.commit(f'refs/tags/{tag}') for tag in tags}
        earlier = {tag: revision for tag, revision in tagged.items() if revision != commit}
        if not earlier:
            raise LockError(f'no release is tagged before {commit}, so the candidate cannot be told from a released one')
        newest = self.git('merge-base', '--independent', *earlier.values()).decode().split()
        if len(newest) != 1:
            raise LockError(f'no single release comes last before {commit}: {newest}')
        return min(tag for tag, revision in earlier.items() if revision == newest[0])


def sha256(content: bytes) -> str:
    return 'sha256:' + hashlib.sha256(content).hexdigest()


def canonical_bytes(document: dict) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + '\n').encode('utf-8')


def _server_state(manifest: dict) -> dict:
    server = manifest['components']['honua-server']
    return {'serverDigest': server['digest'], 'serverRevision': server['sha'],
            'databaseSchema': {'version': str(server['dbSchema']),
                               'migrationJournalSha256': server['migrationJournalSha256']}}


def _qualification_policy(repository: ReleaseRepository, commit: str, release: str) -> bytes:
    path = decision_overrides_path(release)
    if path is None:
        raise LockError(f'{release} names no release line')
    return repository.file(commit, path.relative_to(ROOT).as_posix())


def _platform_lock(manifest: bytes, matrix: bytes, policy: bytes) -> bytes:
    with tempfile.TemporaryDirectory() as scratch:
        directory = Path(scratch)
        (directory / MANIFEST).write_bytes(manifest)
        (directory / MATRIX).write_bytes(matrix)
        (directory / 'policy.json').write_bytes(policy)
        ensure_lock(directory / PLATFORM_LOCK_NAME, directory / MANIFEST, policy=directory / 'policy.json')
        return (directory / PLATFORM_LOCK_NAME).read_bytes()


def platform_lock_at(repository: ReleaseRepository, commit: str) -> bytes:
    """The platform lock the pins of a commit derive."""
    manifest = repository.file(commit, MANIFEST)
    release = str(yaml.safe_load(manifest)['platformRelease'])
    return _platform_lock(manifest, repository.file(commit, MATRIX), _qualification_policy(repository, commit, release))


def _newest_release(repository: ReleaseRepository, commit: str) -> dict:
    tag = repository.newest_release_tag(commit)
    tagged = repository.commit(f'refs/tags/{tag}')
    return {'tag': tag, 'commit': tagged, **_server_state(yaml.safe_load(repository.file(tagged, MANIFEST)))}


def _upgrade(repository: ReleaseRepository, manifest: dict, released: dict) -> dict:
    """The release this candidate must upgrade from; none only up to the first release with a supported upgrade path."""
    if repository.is_upgradable_release(released['tag']):
        return {'previousRelease': released,
                'schemaChanged': released['databaseSchema'] != _server_state(manifest)['databaseSchema']}
    if manifest['platformRelease'] not in RELEASES_WITHOUT_AN_UPGRADE:
        raise LockError(f'{manifest["platformRelease"]} must upgrade from {FIRST_UPGRADABLE_RELEASE} or a later release, '
                        f'but the newest release before it is {released["tag"]}')
    return {'previousRelease': None, 'schemaChanged': None}


def _require_every_identity(platform_lock: bytes) -> None:
    unbound = sorted(name for name, value in Candidate.from_lock(platform_lock).identities.items() if value is None)
    if unbound:
        raise LockError(f'the manifest pins no {", ".join(unbound)}')


def derive(repository: ReleaseRepository, commit: str) -> tuple[dict, bytes]:
    """The candidate lock of a trunk commit, and the platform lock whose digest existing producers call the candidate."""
    repository.require_on_trunk(commit)
    manifest_bytes, matrix_bytes = repository.file(commit, MANIFEST), repository.file(commit, MATRIX)
    manifest = yaml.safe_load(manifest_bytes)
    state, released = _server_state(manifest), _newest_release(repository, commit)
    if released['serverDigest'] == state['serverDigest']:
        raise LockError(f'the candidate server is the one {released["tag"]} already released')
    upgrade = _upgrade(repository, manifest, released)
    installer = {'sourceRevision': manifest['installer']['sha'],
                 'package': published_package(manifest, 'customer'),
                 'qualificationPackage': published_package(manifest, 'qualification')}
    platform_lock = platform_lock_at(repository, commit)
    _require_every_identity(platform_lock)
    components = json.loads(platform_lock)['components']
    document = {
        'schema': SCHEMA,
        'platformRelease': manifest['platformRelease'],
        'source': {'repository': REPOSITORY, 'commit': commit, 'manifestSha256': sha256(manifest_bytes),
                   'matrixSha256': sha256(matrix_bytes)},
        'platformLockSha256': sha256(platform_lock),
        'gatePlanSha256': sha256(repository.file(commit, GATE_PLAN)),
        'releasePromiseSha256': sha256(repository.file(commit, RELEASE_PROMISE)),
        'installer': installer,
        'components': {name: {'sourceRevision': components[name]['source']['revision'],
                              'artifacts': components[name]['artifacts']} for name in LOCKED_COMPONENTS},
        'databaseSchema': state['databaseSchema'],
        **upgrade,
    }
    require_valid(document)
    return document, platform_lock


def require_valid(document: object) -> None:
    schema = json.loads(SCHEMA_FILE.read_text(encoding='utf-8'))
    errors = sorted(jsonschema.Draft202012Validator(schema).iter_errors(document), key=lambda error: error.json_path)
    if errors:
        raise LockError('; '.join(f'{error.json_path}: {error.message[:200]}' for error in errors[:5]))


def _differing_fields(supplied: dict, derived: dict) -> list[str]:
    return sorted(name for name in supplied.keys() | derived.keys()
                  if json.dumps(supplied.get(name), sort_keys=True) != json.dumps(derived.get(name), sort_keys=True))


def verify(content: bytes, repository: ReleaseRepository) -> tuple[dict, bytes]:
    """The lock and its platform lock, once the lock is exactly what its source commit derives."""
    supplied = json.loads(content)
    require_valid(supplied)
    derived, platform_lock = derive(repository, supplied['source']['commit'])
    if canonical_bytes(supplied) != canonical_bytes(derived):
        raise LockError(f'the lock differs from what its source commit derives: {_differing_fields(supplied, derived)}')
    for field, path in (('gatePlanSha256', GATE_PLAN), ('releasePromiseSha256', RELEASE_PROMISE)):
        if derived[field] != sha256((repository.root / path).read_bytes()):
            raise LockError(f'{path} changed after this lock was written: write a new lock')
    return derived, platform_lock


def _write_verified(document: dict, platform_lock: bytes, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    content = canonical_bytes(document)
    (directory / LOCK_NAME).write_bytes(content)
    (directory / PLATFORM_LOCK_NAME).write_bytes(platform_lock)
    if output := os.environ.get('GITHUB_OUTPUT'):
        with open(output, 'a', encoding='utf-8') as stream:
            stream.write(f'candidate_lock_sha256={sha256(content)}\n'
                         f'platform_lock_sha256={document["platformLockSha256"]}\n')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    writer = commands.add_parser('write', help='write the lock of a trunk commit')
    writer.add_argument('--commit', default=ReleaseRepository.trunk, help='trunk commit whose pins to lock')
    writer.add_argument('--out', type=Path, default=Path(LOCK_NAME))
    verifier = commands.add_parser('verify', help='refuse a lock its source commit does not derive')
    verifier.add_argument('--lock', type=Path, required=True)
    verifier.add_argument('--out', type=Path, help=f'directory for the verified {LOCK_NAME} and {PLATFORM_LOCK_NAME}')
    arguments = parser.parse_args(argv)
    repository = ReleaseRepository()
    try:
        if arguments.command == 'write':
            document, _ = derive(repository, repository.commit(arguments.commit))
            arguments.out.write_bytes(canonical_bytes(document))
        else:
            document, platform_lock = verify(arguments.lock.read_bytes(), repository)
            if arguments.out:
                _write_verified(document, platform_lock, arguments.out)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        print(f'::error::candidate lock refused: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    print(sha256(canonical_bytes(document)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
