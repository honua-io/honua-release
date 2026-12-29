"""candidate-lock.json is exactly what one trunk commit pins, or it is refused."""
from __future__ import annotations

import copy
import functools
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

import candidate_lock_file as locks

PREVIOUS_TAG = '2026.1-rc.3'
LATER_CANDIDATE = '2026.1-rc.4'
POLICY = 'contracts/2026.1-qualification-policy.json'


@functools.lru_cache
def checked_out_manifest() -> dict:
    return yaml.safe_load((locks.ROOT / locks.MANIFEST).read_text(encoding='utf-8'))


def pinned_manifest() -> dict:
    manifest = copy.deepcopy(checked_out_manifest())
    for number, (section, version) in enumerate(
            (('package', 'x'), ('qualificationPackage', 'x-qualification')), start=1):
        manifest['installer'][section] = {'url': f'https://example.invalid/candidates/{version}/',
                                          'manifestSha256': f'sha256:{number}{"a" * 63}',
                                          'templateSha256': f'sha256:{number}{"b" * 63}'}
    return manifest


def released_manifest() -> dict:
    manifest = pinned_manifest()
    manifest['components']['honua-server'] |= {'digest': 'sha256:' + 'c' * 64, 'sha': 'c' * 40}
    set_schema(manifest, '1', 'sha256:' + 'd' * 64)
    return manifest


def set_schema(manifest: dict, version: str, journal: str) -> None:
    server = manifest['components']['honua-server']
    server |= {'dbSchema': version, 'migrationJournalSha256': journal}
    server['schemaVersions']['database'] = version


class Trunk:
    """A small release repository whose commits carry real manifests."""

    def __init__(self, root: Path):
        self.repository = locks.ReleaseRepository(root, 'trunk')

    def start(self) -> None:
        self.git('init', '-q', '-b', 'trunk')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        for name in (locks.MATRIX, locks.GATE_PLAN, locks.RELEASE_PROMISE, POLICY):
            self.write(name, (locks.ROOT / name).read_text(encoding='utf-8'))

    def git(self, *arguments: str) -> None:
        subprocess.run(['git', '-C', str(self.repository.root), *arguments], check=True, capture_output=True)

    def write(self, name: str, text: str) -> None:
        path = self.repository.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

    def commit_at(self, moment: str) -> str:
        subprocess.run(['git', '-C', str(self.repository.root), 'commit', '-q', '--allow-empty', '-m', 'later'],
                       check=True, capture_output=True, env={**os.environ, 'GIT_COMMITTER_DATE': moment})
        return self.repository.commit('HEAD')

    def commit(self, manifest: dict) -> str:
        self.write(locks.MANIFEST, yaml.safe_dump(manifest))
        self.git('add', '-A')
        self.git('commit', '-q', '--allow-empty', '-m', 'pins')
        return self.repository.commit('HEAD')


@pytest.fixture(scope='module', autouse=True)
def platform_locks_generated_once():
    """Generating a platform lock takes seconds and depends only on the files it is given."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(locks, '_platform_lock', functools.lru_cache(locks._platform_lock))
        yield


@pytest.fixture(scope='module')
def prepared(tmp_path_factory) -> tuple[Path, Path, dict]:
    """A repository after its previous release, the same one with a candidate on trunk, and that candidate's lock."""
    released, pinned = tmp_path_factory.mktemp('released'), tmp_path_factory.mktemp('pinned')
    trunk = Trunk(released)
    trunk.start()
    trunk.commit(released_manifest())
    trunk.git('tag', PREVIOUS_TAG)
    shutil.copytree(released, pinned, dirs_exist_ok=True)
    candidate = Trunk(pinned)
    document, _ = locks.derive(candidate.repository, candidate.commit(pinned_manifest()))
    return released, pinned, document


@pytest.fixture
def trunk(prepared, tmp_path) -> Trunk:
    return Trunk(shutil.copytree(prepared[0], tmp_path / 'release'))


@pytest.fixture
def candidate(prepared, tmp_path) -> tuple[Trunk, dict]:
    return Trunk(shutil.copytree(prepared[1], tmp_path / 'candidate')), copy.deepcopy(prepared[2])


def test_a_written_lock_verifies_and_names_the_platform_lock(candidate):
    trunk, document = candidate
    verified, platform_lock = locks.verify(locks.canonical_bytes(document), trunk.repository)
    assert verified == document
    assert document['platformLockSha256'] == locks.sha256(platform_lock)
    assert document['previousRelease']['tag'] == PREVIOUS_TAG and document['schemaChanged'] is True


def test_a_lock_still_verifies_after_trunk_moves_on(candidate):
    trunk, document = candidate
    moved = pinned_manifest()
    moved['components']['honua-server']['digest'] = 'sha256:' + 'e' * 64
    trunk.commit(moved)
    trunk.git('tag', LATER_CANDIDATE)
    assert locks.verify(locks.canonical_bytes(document), trunk.repository)[0] == document


def test_the_qualification_policy_is_the_one_of_the_source_commit(candidate):
    trunk, document = candidate
    trunk.write(POLICY, '{"rulings": {}}')
    trunk.commit(pinned_manifest())
    assert locks.verify(locks.canonical_bytes(document), trunk.repository)[0] == document
    with pytest.raises(ValueError, match='honua-helm'):
        locks.derive(trunk.repository, trunk.repository.commit('HEAD'))


def test_whitespace_from_pasting_does_not_change_the_candidate(candidate):
    trunk, document = candidate
    assert locks.verify(json.dumps(document).encode(), trunk.repository)[0] == document


TAMPERINGS = {
    'server image': lambda lock: lock['components']['honua-server']['artifacts'][0].update(digest='sha256:' + 'f' * 64),
    'installer template': lambda lock: lock['installer']['package'].update(templateSha256='sha256:' + 'f' * 64),
    'console bundle': lambda lock: lock['components']['honua-console']['artifacts'][0].update(version='9.9.9'),
    'sdk version': lambda lock: lock['components']['honua-sdk-js']['artifacts'][0].update(version='9.9.9'),
    'mcp standard': lambda lock: lock['components']['geospatial-mcp'].update(sourceRevision='f' * 40),
    'gate plan': lambda lock: lock.update(gatePlanSha256='sha256:' + 'f' * 64),
    'schema flag': lambda lock: lock.update(schemaChanged=False),
    'no previous release': lambda lock: lock.update(previousRelease=None, schemaChanged=None),
    'schema flag as a number': lambda lock: lock.update(schemaChanged=1),
    'missing digest': lambda lock: lock['components']['honua-server']['artifacts'][0].pop('digest'),
    'missing component': lambda lock: lock['components'].pop('honua-sdk-python'),
    'floating version': lambda lock: lock['components']['honua-sdk-js']['artifacts'][0].update(version='latest'),
    'unknown field': lambda lock: lock.update(waived=True),
}


@pytest.mark.parametrize('tamper', TAMPERINGS.values(), ids=TAMPERINGS.keys())
def test_an_edited_lock_is_refused(candidate, tamper):
    trunk, document = candidate
    edited = copy.deepcopy(document)
    tamper(edited)
    with pytest.raises(locks.LockError):
        locks.verify(locks.canonical_bytes(edited), trunk.repository)


def test_a_commit_that_is_not_on_trunk_is_refused(candidate):
    trunk, document = candidate
    trunk.git('checkout', '-q', '-b', 'unreviewed')
    unreviewed = trunk.commit(pinned_manifest())
    with pytest.raises(locks.LockError, match='is not on trunk'):
        locks.verify(locks.canonical_bytes(document | {'source': document['source'] | {'commit': unreviewed}}),
                     trunk.repository)


@pytest.mark.parametrize('rules', [locks.GATE_PLAN, locks.RELEASE_PROMISE])
def test_rules_changed_after_the_lock_was_written_need_a_new_lock(candidate, rules):
    trunk, document = candidate
    trunk.write(rules, '{}')
    with pytest.raises(locks.LockError, match='write a new lock'):
        locks.verify(locks.canonical_bytes(document), trunk.repository)


def test_a_tag_named_like_the_trunk_branch_cannot_stand_in_for_it(tmp_path, candidate):
    trunk, _ = candidate
    clone = tmp_path / 'clone'
    subprocess.run(['git', 'clone', '-q', str(trunk.repository.root), str(clone)], check=True, capture_output=True)
    checkout = Trunk(clone)
    checkout.git('config', 'user.name', 'Test')
    checkout.git('config', 'user.email', 'test@example.invalid')
    checkout.repository = locks.ReleaseRepository(clone)
    checkout.git('checkout', '-q', '-b', 'unreviewed')
    unreviewed = checkout.commit(pinned_manifest())
    checkout.git('tag', 'origin/trunk')
    with pytest.raises(locks.LockError, match='is not on'):
        checkout.repository.require_on_trunk(unreviewed)


def test_an_unpublished_installer_package_cannot_be_locked(trunk):
    manifest = pinned_manifest()
    manifest['installer']['package']['templateSha256'] = 'pending'
    with pytest.raises(ValueError, match='has not published'):
        locks.derive(trunk.repository, trunk.commit(manifest))


def test_the_schema_is_unchanged_only_when_version_and_journal_are(trunk):
    manifest, released = pinned_manifest(), released_manifest()['components']['honua-server']
    set_schema(manifest, released['dbSchema'], released['migrationJournalSha256'])
    document, _ = locks.derive(trunk.repository, trunk.commit(manifest))
    assert document['schemaChanged'] is False


def test_an_already_released_server_is_not_a_candidate(trunk):
    with pytest.raises(locks.LockError, match='already released'):
        locks.derive(trunk.repository, trunk.commit(released_manifest()))


def test_the_previous_release_is_the_newest_one_before_the_candidate(trunk):
    trunk.git('tag', '-m', 'signed', 'honua-2026.1', PREVIOUS_TAG)
    trunk.git('tag', 'nightly-lock/2026.1-rc.9')
    published = trunk.commit_at('2001-01-01T00:00:00Z')
    trunk.git('tag', 'honua-2026.1.1')
    candidate = trunk.commit_at('2001-01-02T00:00:00Z')
    trunk.git('tag', '2026.1-rc.10')
    assert trunk.repository.newest_release_tag(published) == PREVIOUS_TAG
    assert trunk.repository.newest_release_tag(candidate) == 'honua-2026.1.1'
    assert trunk.repository.is_upgradable_release('honua-2026.1.1')


def rename_previous_release(trunk: Trunk, tag: str) -> None:
    trunk.git('tag', tag, PREVIOUS_TAG)
    trunk.git('tag', '-d', PREVIOUS_TAG)


@pytest.mark.parametrize('release', ['2026.1-rc.2', '2026.1-rc.3'])
def test_a_candidate_up_to_the_first_upgradable_release_has_no_previous_release(trunk, monkeypatch, release):
    _, platform_lock = locks.derive(trunk.repository, trunk.commit(pinned_manifest()))
    monkeypatch.setattr(locks, '_platform_lock', lambda *_: platform_lock)
    rename_previous_release(trunk, '2026.1-rc.2')
    commit = trunk.commit(pinned_manifest() | {'platformRelease': release})
    document, _ = locks.derive(trunk.repository, commit)
    assert (document['previousRelease'], document['schemaChanged']) == (None, None)
    assert locks.verify(locks.canonical_bytes(document), trunk.repository)[0] == document


@pytest.mark.parametrize('release', [LATER_CANDIDATE, '2026.1', '2026.2-rc.1'])
def test_a_later_candidate_without_an_upgradable_release_before_it_is_refused(trunk, release):
    rename_previous_release(trunk, '2026.1-rc.2')
    commit = trunk.commit(pinned_manifest() | {'platformRelease': release})
    with pytest.raises(locks.LockError, match='must upgrade from 2026.1-rc.3 or a later release'):
        locks.derive(trunk.repository, commit)


def test_the_first_upgradable_release_counts_under_its_published_tag_name(trunk):
    rename_previous_release(trunk, 'honua-2026.1-rc.3')
    document, _ = locks.derive(trunk.repository, trunk.commit(pinned_manifest()))
    assert document['previousRelease']['tag'] == 'honua-2026.1-rc.3'


def test_a_server_released_without_an_upgrade_path_is_still_not_a_candidate(trunk):
    rename_previous_release(trunk, '2026.1-rc.2')
    with pytest.raises(locks.LockError, match='already released'):
        locks.derive(trunk.repository, trunk.commit(released_manifest() | {'platformRelease': '2026.1-rc.3'}))


def test_the_command_reports_a_refusal_and_writes_nothing(tmp_path, capsys):
    supplied = tmp_path / 'lock.json'
    supplied.write_text('{"schema": "honua.candidate-lock/v1"}')
    assert locks.main(['verify', '--lock', str(supplied), '--out', str(tmp_path / 'verified')]) == 1
    assert 'candidate lock refused' in capsys.readouterr().err
    assert not (tmp_path / 'verified').exists()
