from __future__ import annotations

import hashlib
from http import HTTPStatus
import json
import sys
import types

import pytest
import yaml

import installer_package as pkg
from candidate_prefix import is_candidate_prefix

PREFIX = 'https://packages.example.test/candidate/abc/'
TEMPLATE = b'Resources:\n  A:\n    Type: x\n'
CONSOLE_HEX = '5' * 64


def _manifest_bytes(template_hex: str | None = None) -> bytes:
    digests = {'console.zip': CONSOLE_HEX, 'deploy.yaml': template_hex or hashlib.sha256(TEMPLATE).hexdigest()}
    return json.dumps({'version': '2026.1-rc.3', 'sha256': digests}, indent=2).encode() + b'\n'


def _pins(manifest_bytes: bytes = b'', **overrides) -> dict:
    package = {'url': PREFIX, 'manifestSha256': pkg.sha256_digest(manifest_bytes or _manifest_bytes()),
               'templateSha256': pkg.sha256_digest(TEMPLATE), **overrides}
    return {'installer': {'sha': '4' * 40, 'package': package}}


class FakeHost:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files, self.requested = files, []

    def __call__(self, url: str) -> bytes:
        self.requested.append(url)
        if url not in self.files:
            raise pkg.PackageError(f'{url} answered HTTP 404')
        return self.files[url]


def _host(manifest_bytes: bytes | None = None, template: bytes = TEMPLATE) -> FakeHost:
    return FakeHost({PREFIX + 'manifest.json': manifest_bytes or _manifest_bytes(), PREFIX + 'deploy.yaml': template})


def _write_manifest(tmp_path, document: dict):
    path = tmp_path / 'platform-manifest.yaml'
    path.write_text(yaml.safe_dump(document), encoding='utf-8')
    return path


@pytest.mark.parametrize('package', [
    {'url': 'pending', 'manifestSha256': 'pending', 'templateSha256': 'pending'},
    {'url': PREFIX, 'manifestSha256': 'sha256:' + '1' * 64, 'templateSha256': 'pending'},
    {'url': PREFIX, 'templateSha256': 'sha256:' + '1' * 64},
    None,
])
def test_a_pending_or_missing_package_fails_before_any_network_call(tmp_path, capsys, package):
    host = _host()
    manifest = _write_manifest(tmp_path, {'installer': {'sha': '4' * 40, **({'package': package} if package else {})}})
    assert pkg.main(['--manifest', str(manifest), '--out', str(tmp_path / 'out')], fetch=host) == 1
    assert host.requested == []
    error = capsys.readouterr().err
    assert error.startswith('::error::') and 'has not published the installer package' in error
    assert 'no stack can be installed from the candidate' in error and not (tmp_path / 'out').exists()


@pytest.mark.parametrize('overrides', [
    {'url': 'http://packages.example.test/candidate/abc/'},
    {'url': PREFIX + 'deploy.yaml'},
    {'templateSha256': '1' * 64},
])
def test_malformed_pins_are_refused_before_any_network_call(overrides):
    with pytest.raises(pkg.PackageError):
        pkg.published_package(_pins(**overrides))


def test_the_verified_template_is_written_and_its_url_reported(tmp_path, monkeypatch, capsys):
    output = tmp_path / 'github-output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    host = _host()
    manifest = _write_manifest(tmp_path, _pins())
    assert pkg.main(['--manifest', str(manifest), '--out', str(tmp_path / 'out')], fetch=host) == 0
    assert (tmp_path / 'out' / 'deploy.yaml').read_bytes() == TEMPLATE
    assert (tmp_path / 'out' / 'manifest.json').read_bytes() == _manifest_bytes()
    assert output.read_text() == f'template_url={PREFIX}deploy.yaml\n'
    assert host.requested == [PREFIX + 'manifest.json', PREFIX + 'deploy.yaml']
    assert capsys.readouterr().out.strip() == PREFIX + 'deploy.yaml'


def test_a_manifest_that_is_not_the_pinned_bytes_is_refused():
    pins = _pins()['installer']['package']
    with pytest.raises(pkg.PackageError, match='manifestSha256'):
        pkg.verified_package(pins, _host(_manifest_bytes() + b' '))


def test_a_manifest_naming_another_template_is_refused():
    other = _manifest_bytes('6' * 64)
    pins = _pins(other)['installer']['package']
    with pytest.raises(pkg.PackageError, match='does not record installer.package.templateSha256'):
        pkg.verified_package(pins, _host(other))


def test_a_template_that_is_not_the_pinned_bytes_is_refused():
    pins = _pins()['installer']['package']
    with pytest.raises(pkg.PackageError, match='deploy.yaml does not match'):
        pkg.verified_package(pins, _host(template=TEMPLATE + b'# changed\n'))


def test_an_unreachable_package_fails_closed(tmp_path, capsys):
    manifest = _write_manifest(tmp_path, _pins())
    assert pkg.main(['--manifest', str(manifest), '--out', str(tmp_path / 'out')], fetch=FakeHost({})) == 1
    assert 'HTTP 404' in capsys.readouterr().err


def test_the_packaged_console_digest_comes_from_the_package_manifest():
    assert pkg.packaged_console_sha256(_manifest_bytes()) == 'sha256:' + CONSOLE_HEX
    with pytest.raises(pkg.PackageError, match='console.zip'):
        pkg.packaged_console_sha256(json.dumps({'sha256': {'deploy.yaml': '6' * 64}}).encode())
    with pytest.raises(pkg.PackageError, match='sha256 map'):
        pkg.packaged_console_sha256(b'[]')


def test_the_live_fetch_sends_no_ambient_credentials_and_follows_no_redirects(monkeypatch):
    seen = {}

    class Response:
        status_code, content = HTTPStatus.FOUND, b''

    class Session:
        trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url, **kwargs):
            seen.update(trust_env=self.trust_env, **kwargs)
            return Response()

    monkeypatch.setitem(sys.modules, 'requests', types.SimpleNamespace(Session=Session, RequestException=OSError))
    with pytest.raises(pkg.PackageError, match=f'HTTP {HTTPStatus.FOUND}'):
        pkg.anonymous_https_get(PREFIX + 'manifest.json')
    assert seen['trust_env'] is False and seen['allow_redirects'] is False


@pytest.mark.parametrize('url', [
    'https://user:secret@candidates.example/rc3/', 'https://candidates.example/rc3/?x=1',
    'https://candidates.example/rc3/#part', 'https://candidates.example/rc3', 'http://candidates.example/rc3/',
    'https://candidates.example/r c3/',
])
def test_a_prefix_that_could_carry_credentials_or_extra_parts_is_refused(url):
    assert not is_candidate_prefix(url)
    assert is_candidate_prefix('https://candidates.example/rc3/')
