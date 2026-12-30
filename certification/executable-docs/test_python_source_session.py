"""Cleanup controls for ReaderSocket shutdown in python_source_session."""
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import python_source_channel as channel
import python_source_inputs as inputs
import python_source_node
import python_source_session as session

DIGEST = "sha256:" + "0" * 64
REAL_THREAD = threading.Thread


class _FakeServer:
    def __init__(self, path, broker, captured):
        self.stopped = threading.Event()
        self.shutdown_called = False
        self.closed = False
        captured["server"] = self

    def serve_forever(self):
        self.stopped.wait(timeout=5)

    def shutdown(self):
        self.shutdown_called = True
        self.stopped.set()

    def server_close(self):
        self.closed = True


class _FakeThread:
    def __init__(self, *, target, daemon, captured):
        self._real = REAL_THREAD(target=target, daemon=True)
        self.daemon = daemon
        if getattr(target, "__name__", "") == "serve_forever":
            captured["thread"] = self

    def start(self):
        self._real.start()

    def join(self, timeout=None):
        self._real.join(timeout=timeout)

    def is_alive(self):
        return self._real.is_alive()


class _FakeProcess:
    def __init__(self, cmd, **kwargs):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()

    def poll(self):
        return 0

    def wait(self):
        return 0


class _FakeChannel:
    def __init__(self, *args, **kwargs):
        pass

    def request(self, payload):
        return {}


def _prepared_fixture(tmp_path):
    originals = tmp_path / "originals"
    (originals / "proposal/build").mkdir(parents=True)
    (originals / "proposal/build/tool.whl").write_bytes(b"wheel")
    launcher = mock.Mock()
    launcher.inspect_container.return_value = {
        "status": "created", "running": False, "exitCode": 0, "ownerNonce": "n"
    }
    launcher.validate_container.return_value = None
    return {
        "selection": {
            "image": {"indexDigest": DIGEST, "configDigest": DIGEST},
            "subject": {"repository": "honua-io/honua-sdk-python", "sourceSha": "a" * 40},
            "innerProposalSha256": "b" * 64,
        },
        "originals": originals,
        "launcher": launcher,
        "policy": {"executionBinding": {"implementationPackagingFilename": "tool.whl"}},
        "declarations": [{
            "document": "README.md",
            "documentSha256": "c" * 64,
            "blockIndex": 0,
            "blockSha256": "d" * 64,
            "blockBytes": "pip install .\n",
            "invocations": [{"command": "pip install ."}],
        }],
        "files": [],
    }


def _fake_docker_pair():
    created = {}

    def fake_create(**kwargs):
        cid = f"{len(created):064x}"
        created[cid] = {
            "home": kwargs["home"],
            "cwd": kwargs["cwd"],
            "path": kwargs.get("path") or "/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        }
        return cid, f"nonce-{len(created)}"

    def fake_docker(*arguments):
        if arguments[:2] == ("image", "inspect"):
            return f'{{"Id":"{DIGEST}","RepoDigests":["python@{DIGEST}"],"Os":"linux","Architecture":"amd64"}}'.encode()
        if arguments[:2] == ("inspect", "--format") and "NetworkMode" in arguments[2]:
            return b'"none"'
        meta = created[arguments[-1]]
        return json.dumps({
            "env": ["PYTHONDONTWRITEBYTECODE=1", f"HOME={meta['home']}", f"PATH={meta['path']}"],
            "cwd": meta["cwd"],
            "pidMode": "",
            "privileged": False,
            "capAdd": None,
            "capDrop": ["ALL"],
            "securityOpt": ["no-new-privileges=true"],
            "tty": False,
        }).encode()

    return fake_create, fake_docker


def _patch_session(tmp_path, monkeypatch, server_factory, terminal_fn, captured):
    prepared = _prepared_fixture(tmp_path)
    fake_create, fake_docker = _fake_docker_pair()
    monkeypatch.setattr(session, "prepare_outer", lambda *args: prepared)
    monkeypatch.setattr(python_source_node, "prepare", lambda *args: (tmp_path / "node", {}))
    monkeypatch.setattr(python_source_node, "require_node", lambda *args: False)
    monkeypatch.setattr(session, "_docker", fake_docker)
    monkeypatch.setattr(session, "_create", fake_create)
    monkeypatch.setattr(session, "_terminal", terminal_fn)
    monkeypatch.setattr(session, "validate_original_phases", lambda *args: {"cloneRequired": False})
    monkeypatch.setattr(session, "WorkerChannel", _FakeChannel)
    monkeypatch.setattr(session, "BlockBroker", lambda **kwargs: mock.Mock())
    monkeypatch.setattr(session, "ReaderSocket", server_factory)
    monkeypatch.setattr(
        session.threading,
        "Thread",
        lambda *, target, daemon=False: _FakeThread(target=target, daemon=daemon, captured=captured),
    )
    monkeypatch.setattr(session.subprocess, "run", lambda *a, **k: mock.Mock(returncode=0, stdout=b"", stderr=b""))
    monkeypatch.setattr(session.subprocess, "Popen", _FakeProcess)
    monkeypatch.setattr(session, "canonical_layout", lambda *args: {
        "originalsDirectory": Path("/originals"),
        "toolWheel": Path("/tool.whl"),
    })
    monkeypatch.setattr(inputs, "retain_originals", lambda *args: None)


def _dirs(tmp_path):
    names = ("fetch", "impl", "subject", "out")
    paths = [tmp_path / name for name in names]
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)
    return paths


def test_reader_socket_shuts_down_and_uses_daemon_thread_when_terminal_raises(tmp_path, monkeypatch):
    captured = {}
    refusal = inputs.InputRefusal("owned source container nonce changed")

    def fake_terminal(container, owner, _launcher, directory):
        if directory.name.startswith("reader-"):
            raise refusal
        return True

    _patch_session(tmp_path, monkeypatch, lambda p, b: _FakeServer(p, b, captured), fake_terminal, captured)
    raised = None
    try:
        try:
            session.run(*_dirs(tmp_path))
        except Exception as exc:
            raised = exc
        server, thread = captured["server"], captured["thread"]
        assert isinstance(raised, inputs.InputRefusal)
        assert thread.daemon is True
        assert server.shutdown_called is True
        assert server.closed is True
        assert thread.is_alive() is False
    finally:
        if "server" in captured:
            captured["server"].stopped.set()
        if "thread" in captured:
            captured["thread"].join(timeout=2)


def test_reader_socket_shuts_down_and_uses_daemon_thread_when_terminal_returns_false(tmp_path, monkeypatch):
    captured = {}

    def fake_terminal(container, owner, _launcher, directory):
        return not directory.name.startswith("reader-")

    _patch_session(tmp_path, monkeypatch, lambda p, b: _FakeServer(p, b, captured), fake_terminal, captured)
    raised = None
    try:
        try:
            session.run(*_dirs(tmp_path))
        except Exception as exc:
            raised = exc
        server, thread = captured["server"], captured["thread"]
        assert isinstance(raised, inputs.InputRefusal)
        assert "lifecycle" in str(raised)
        assert thread.daemon is True
        assert server.shutdown_called is True
        assert server.closed is True
        assert thread.is_alive() is False
    finally:
        if "server" in captured:
            captured["server"].stopped.set()
        if "thread" in captured:
            captured["thread"].join(timeout=2)


def test_real_reader_socket_returns_promptly_with_silent_client_and_unconfirmed_cleanup(tmp_path, monkeypatch):
    captured = {}
    sock_dir = tempfile.TemporaryDirectory(prefix="honua-sock-")
    sock_path = Path(sock_dir.name) / "request.sock"
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    real_thread = threading.Thread

    def real_server(unused_path, broker):
        server = channel.ReaderSocket(sock_path, broker)
        captured["server"] = server
        return server

    def fake_terminal(container, owner, _launcher, directory):
        if directory.name.startswith("reader-"):
            return False
        return True

    def start_and_hold(cmd, **kwargs):
        if cmd[:2] == ["docker", "start"] and cmd[2] == "--attach" and len(cmd) == 4:
            client.connect(str(sock_path))
            time.sleep(0.05)
        return _FakeProcess(cmd, **kwargs)

    _patch_session(tmp_path, monkeypatch, real_server, fake_terminal, captured)
    monkeypatch.setattr(session.subprocess, "Popen", start_and_hold)
    result = {}

    def run_target():
        try:
            session.run(*_dirs(tmp_path))
        except Exception as exc:
            result["raised"] = exc

    runner_thread = real_thread(target=run_target, daemon=True)
    started = time.monotonic()
    runner_thread.start()
    runner_thread.join(timeout=4.0)
    elapsed = time.monotonic() - started
    try:
        assert runner_thread.is_alive() is False
        assert elapsed < 3.5
        assert isinstance(result.get("raised"), inputs.InputRefusal)
        assert "lifecycle" in str(result["raised"])
        assert captured["thread"].daemon is True
        assert captured["server"].socket.fileno() == -1
    finally:
        client.close()
        if "thread" in captured:
            captured["thread"].join(timeout=2)
        sock_dir.cleanup()
