import hashlib
import io
import json
import zipfile

import pytest

import static_bundle

SHA = 'a' * 40
REPO = 'honua-io/honua-console'


def _artifact_zip(inner: bytes, version: str = '0.0.0-trunk.aaaaaaaaaaaa') -> bytes:
    asset = f'honua-console-{version}.zip'
    receipt = {'asset': asset, 'version': version, 'sha256': hashlib.sha256(inner).hexdigest()}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(asset, inner)
        archive.writestr(asset + '.json', json.dumps(receipt))
    return buffer.getvalue()


class FakeGitHub:
    def __init__(self, payloads):
        self.payloads = payloads

    def json(self, path):
        if path.startswith(f'repos/{REPO}/actions/runs?'):
            return {'workflow_runs': [{'id': run_id, 'path': '.github/workflows/static-bundle.yml',
                                       'head_sha': SHA, 'event': 'push', 'conclusion': 'success'}
                                      for run_id in self.payloads]}
        run_id = int(path.split('/runs/')[1].split('/')[0])
        return {'artifacts': [{'id': run_id, 'name': 'console-static-release', 'expired': False}]}

    def download(self, path):
        return self.payloads[int(path.split('/artifacts/')[1].split('/')[0])]


def _component(inner: bytes) -> dict:
    return {'repository': f'https://github.com/{REPO}', 'artifact': 'actions-artifact:console-static-release',
            'artifactSourceRevision': SHA, 'artifactSha256': 'sha256:' + hashlib.sha256(inner).hexdigest()}


def test_fetch_writes_the_pinned_bundle_and_its_receipt_beside_it(tmp_path):
    pinned = b'pinned console bytes'
    github = FakeGitHub({2: _artifact_zip(b'a later rebuild'), 1: _artifact_zip(pinned)})
    path = static_bundle.fetch_pinned(github, _component(pinned), tmp_path)
    assert path.name == 'honua-console-0.0.0-trunk.aaaaaaaaaaaa.zip' and path.read_bytes() == pinned
    receipt = json.loads(path.with_name(path.name + '.json').read_text())
    assert receipt['sha256'] == hashlib.sha256(pinned).hexdigest()


def test_fetch_refuses_when_no_artifact_holds_the_pinned_bytes(tmp_path):
    github = FakeGitHub({1: _artifact_zip(b'other bytes')})
    with pytest.raises(static_bundle.Unavailable, match='pinned bundle'):
        static_bundle.fetch_pinned(github, _component(b'pinned console bytes'), tmp_path)
    assert not list(tmp_path.iterdir())
