"""The source revision an image is tied to comes from the registry's own labels."""
import json
import subprocess

import pytest

import image_platforms

COORDINATE, DIGEST = 'ghcr.io/honua-io/honua-server', 'sha256:' + 'a' * 64
REVISION = 'b' * 40


def image(revision=None):
    return {'config': {'Labels': {image_platforms.REVISION_LABEL: revision} if revision else None}}


@pytest.fixture
def registry(monkeypatch):
    """Answer the registry inspection with the given document and record the commands it was asked for."""
    commands = []

    def answer(document):
        def run(command, **_):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, json.dumps(document).encode(), b'')
        monkeypatch.setattr(image_platforms.subprocess, 'run', run)
        return commands
    return answer


def test_each_architecture_reports_its_own_label(registry):
    commands = registry({'linux/amd64': image(REVISION), 'linux/arm64': image('c' * 40)})
    assert image_platforms.registry_image_revisions(COORDINATE, DIGEST) == {'amd64': REVISION, 'arm64': 'c' * 40}
    assert commands == [['docker', 'buildx', 'imagetools', 'inspect', f'{COORDINATE}@{DIGEST}',
                         '--format', '{{json .Image}}']]


@pytest.mark.parametrize('unlabelled', [image(), {'config': {}}, {'config': None}, {}])
def test_an_unlabelled_image_reports_no_revision(registry, unlabelled):
    registry({'linux/amd64': image(REVISION), 'linux/arm64': unlabelled})
    assert image_platforms.registry_image_revisions(COORDINATE, DIGEST) == {'amd64': REVISION, 'arm64': None}


def test_attestation_entries_are_not_images(registry):
    registry({'linux/amd64': image(REVISION), 'unknown/unknown': image('d' * 40), 'linux/arm64': None})
    assert image_platforms.registry_image_revisions(COORDINATE, DIGEST) == {'amd64': REVISION}


@pytest.mark.parametrize('document', [[], None, 'amd64'])
def test_a_registry_answer_that_is_no_object_is_refused(registry, document):
    registry(document)
    with pytest.raises(ValueError, match='not an object'):
        image_platforms.registry_image_revisions(COORDINATE, DIGEST)


@pytest.mark.parametrize('coordinate, digest', [(COORDINATE, 'latest'), (f'{COORDINATE}@{DIGEST}', DIGEST)])
def test_only_an_exact_digest_is_inspected(registry, coordinate, digest):
    commands = registry({})
    with pytest.raises(ValueError):
        image_platforms.registry_image_revisions(coordinate, digest)
    assert commands == []


def test_a_digest_of_one_platform_reports_its_label(registry):
    registry({'architecture': 'amd64', 'os': 'linux', **image(REVISION)})
    assert image_platforms.registry_image_revisions(COORDINATE, DIGEST) == {'amd64': REVISION}
