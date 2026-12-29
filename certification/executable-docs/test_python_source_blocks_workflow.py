"""The credentialed venue cannot accept an arbitrary PR/ref or leak its token."""
from pathlib import Path

import yaml


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/python-source-blocks.yml"


def test_only_protected_dispatch_can_reach_fixed_fetch_and_source_execution():
    workflow = yaml.safe_load(WORKFLOW.read_bytes())
    assert workflow.get("on", workflow.get(True)) == {"workflow_dispatch": None}
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] is False
    job = workflow["jobs"]["execute"]
    assert job["if"] == "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/trunk' && github.repository == 'honua-io/honua-release'"
    steps = job["steps"]
    assert steps[0]["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
    credentialed = [row for row in steps if "RELEASE_GH_TOKEN" in str(row)]
    assert len(credentialed) == 1
    assert credentialed[0]["env"] == {"GH_TOKEN": "${{ secrets.RELEASE_GH_TOKEN }}"}
    assert "fetch_python_source_inputs.py" in credentialed[0]["run"]
    native = next(row for row in steps if "exercise_python_source_runtime.py" in row.get("run", ""))
    execute = next(row for row in steps if "python_source_session.py" in row.get("run", ""))
    assert steps.index(native) < steps.index(credentialed[0]) < steps.index(execute)
    assert "env" not in native and "env" not in execute
    assert not any("--action generate" in row.get("run", "") for row in steps)


def test_source_block_artifact_preserves_receipts_without_reuploading_original_inputs_or_venvs():
    workflow = yaml.safe_load(WORKFLOW.read_bytes())
    upload = workflow["jobs"]["execute"]["steps"][-1]
    assert upload["if"] == "always()"
    paths = upload["with"]["path"].splitlines()
    assert not any("originals" in path or "environment" in path or "original.zip" in path or "/node-prerequisite/prefix" in path for path in paths)
    for suffix in ("/evidence/*", "/wire/*", "/reader-*/bridge/original-block.sh", "/clone-staging/*/command-*", "/node-prerequisite/*.json", "/reader-*/bridge/node-prerequisite.json"):
        assert any(path.endswith(suffix) for path in paths)
    assert upload["with"]["if-no-files-found"] == "error"


def _run_session_with_terminal(tmp_path, monkeypatch, terminal_side_effect):
    import io
    import json
    import sys
    import threading
    from unittest import mock

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import python_source_inputs as inputs
    import python_source_node
    import python_source_session as session

    fetch = tmp_path / "fetch"
    implementation = tmp_path / "impl"
    subject = tmp_path / "subject"
    output = tmp_path / "out"
    originals = tmp_path / "originals"
    for directory in (fetch, implementation, subject, output, originals / "proposal/build"):
        directory.mkdir(parents=True)
    (originals / "proposal/build/tool.whl").write_bytes(b"wheel")
    digest = "sha256:" + "0" * 64
    source_sha = "a" * 40
    launcher = mock.Mock()
    launcher.inspect_container.return_value = {"status": "created", "running": False, "exitCode": 0, "ownerNonce": "n"}
    launcher.validate_container.return_value = None
    prepared = {
        "selection": {
            "image": {"indexDigest": digest, "configDigest": digest},
            "subject": {"repository": "honua-io/honua-sdk-python", "sourceSha": source_sha},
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
    captured = {}

    class FakeServer:
        def __init__(self, path, broker):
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

    real_thread = threading.Thread

    class FakeThread:
        def __init__(self, *, target, daemon=False):
            self.inner = real_thread(target=target, daemon=True)
            self.daemon = daemon
            captured["thread"] = self

        def start(self):
            self.inner.start()

        def join(self, timeout=None):
            self.inner.join(timeout=timeout)

        def is_alive(self):
            return self.inner.is_alive()

    class FakeProcess:
        def __init__(self, cmd, **kwargs):
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO()
            self.returncode = 0

        def poll(self):
            return 0

        def wait(self):
            return 0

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
            return f'{{"Id":"{digest}","RepoDigests":["python@{digest}"],"Os":"linux","Architecture":"amd64"}}'.encode()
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

    class FakeChannel:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, payload):
            return {}

    def fake_terminal(container, owner, _launcher, directory):
        if directory.name.startswith("reader-"):
            if callable(terminal_side_effect):
                return terminal_side_effect()
            raise terminal_side_effect
        return True

    def fake_run(command, **kwargs):
        return mock.Mock(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(session, "prepare_outer", lambda *args: prepared)
    monkeypatch.setattr(python_source_node, "prepare", lambda *args: (tmp_path / "node", {}))
    monkeypatch.setattr(python_source_node, "require_node", lambda *args: False)
    monkeypatch.setattr(session, "_docker", fake_docker)
    monkeypatch.setattr(session, "_create", fake_create)
    monkeypatch.setattr(session, "_terminal", fake_terminal)
    monkeypatch.setattr(session, "validate_original_phases", lambda *args: {"cloneRequired": False})
    monkeypatch.setattr(session, "WorkerChannel", FakeChannel)
    monkeypatch.setattr(session, "BlockBroker", lambda **kwargs: mock.Mock())
    monkeypatch.setattr(session, "ReaderSocket", FakeServer)
    monkeypatch.setattr(session.threading, "Thread", FakeThread)
    monkeypatch.setattr(session.subprocess, "run", fake_run)
    monkeypatch.setattr(session.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(session, "canonical_layout", lambda *args: {
        "originalsDirectory": Path("/originals"),
        "toolWheel": Path("/tool.whl"),
    })
    monkeypatch.setattr(inputs, "retain_originals", lambda *args: None)

    raised = None
    try:
        session.run(fetch, implementation, subject, output)
    except Exception as exc:
        raised = exc
    finally:
        server = captured.get("server")
        thread = captured.get("thread")
        if server is not None:
            server.stopped.set()
        if thread is not None:
            thread.inner.join(timeout=2)
    return raised, captured["server"], captured["thread"]


def test_reader_socket_shuts_down_and_uses_daemon_thread_when_terminal_raises(tmp_path, monkeypatch):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import python_source_inputs as inputs

    raised, server, thread = _run_session_with_terminal(
        tmp_path, monkeypatch, inputs.InputRefusal("owned source container nonce changed")
    )
    assert isinstance(raised, inputs.InputRefusal)
    assert thread.daemon is True
    assert server.shutdown_called is True
    assert server.closed is True
    assert thread.is_alive() is False


def test_reader_socket_shuts_down_and_uses_daemon_thread_when_terminal_returns_false(tmp_path, monkeypatch):
    raised, server, thread = _run_session_with_terminal(tmp_path, monkeypatch, lambda: False)
    assert thread.daemon is True
    assert server.shutdown_called is True
    assert server.closed is True
    assert thread.is_alive() is False
