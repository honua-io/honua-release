"""The release bundle dispatches a pinned producer through a ref at its commit, never the commit itself."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).with_name("dispatch-and-collect.sh")
PIN, TRUNK = "a" * 40, "b" * 40
FAKE_GH = '''#!{python}
import json, os, pathlib, sys
state = pathlib.Path(os.environ["GH_STATE"]); doc = json.loads(state.read_text()); args = sys.argv[1:]
def fail(status, message):
    print(json.dumps({{"message": message, "status": status}})); print(f"gh: {{message}} (HTTP {{status}})", file=sys.stderr); sys.exit(1)
def head(ref):
    return doc["refs"].get(ref) or doc["refs"].get("refs/heads/" + ref)
if args[:2] == ["workflow", "run"]:
    ref = args[args.index("--ref") + 1]
    doc["dispatched"] = ref; state.write_text(json.dumps(doc))
    if not head(ref): fail(422, "No ref found for: " + ref)
    doc["head"] = head(ref); state.write_text(json.dumps(doc))
    print("https://github.com/o/r/actions/runs/7")
elif args[:2] == ["run", "watch"]: pass
elif args[:2] == ["run", "download"]:
    (pathlib.Path(args[args.index("--dir") + 1]) / "receipt-in.json").write_text("{{}}")
else:
    path = next(a for a in args if a.startswith("repos/"))
    if path.endswith("/commits/trunk"): print(json.dumps({{"sha": doc["refs"]["refs/heads/trunk"]}}))
    elif path.endswith("/git/refs"):
        body = json.load(sys.stdin)
        if body["ref"] in doc["refs"]: fail(422, "Reference already exists")
        doc["refs"][body["ref"]] = body["sha"]; state.write_text(json.dumps(doc)); print("{{}}")
    elif "/git/ref/" in path:
        ref = "refs/" + path.split("/git/ref/")[1]
        print(json.dumps({{"ref": ref, "object": {{"type": "commit", "sha": doc["refs"][ref]}}}}))
    elif path.endswith("/runs/7"):
        print(json.dumps({{"event": "workflow_dispatch", "head_sha": doc["head"], "path": ".github/workflows/p.yml",
                          "name": "P", "conclusion": "success", "run_attempt": 1, "html_url": "u"}}))
    elif "/runs/7/artifacts" in path:
        print(json.dumps({{"artifacts": [{{"id": 9, "name": "proof-7", "expired": False, "workflow_run": {{"id": 7}}}}]}}))
    else: fail(404, path)
'''


def _dispatch(tmp_path: Path, refs: dict[str, str]):
    gh = tmp_path / "bin/gh"
    gh.parent.mkdir()
    gh.write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")
    gh.chmod(0o755)
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"refs": refs}), encoding="utf-8")
    env = {**os.environ, "PATH": f"{gh.parent}:{os.environ['PATH']}", "GH_STATE": str(state_file)}
    done = subprocess.run(
        ["bash", str(SCRIPT), "--id", "x", "--repo", "o/r", "--workflow", "p.yml",
         "--workflow-path", ".github/workflows/p.yml", "--workflow-name", "P", "--artifact-name", "proof-{run_id}",
         "--receipt-name", "receipt-in.json", "--out-dir", str(tmp_path / "out"), "--expected-head-sha", PIN],
        env=env, capture_output=True, text=True, check=False)
    return done, json.loads(state_file.read_text(encoding="utf-8"))


@pytest.mark.parametrize("refs,dispatched", [
    ({"refs/heads/trunk": TRUNK}, f"refs/tags/nightly-candidate/{PIN}"),
    ({"refs/heads/trunk": PIN}, "refs/heads/trunk"),
])
def test_the_pinned_commit_is_dispatched_through_a_ref_at_it(tmp_path, refs, dispatched):
    done, state = _dispatch(tmp_path, refs)
    assert done.returncode == 0, done.stderr
    assert state["dispatched"] == dispatched
    assert json.loads((tmp_path / "out/metadata.json").read_text(encoding="utf-8"))["headSha"] == PIN


def test_a_tag_that_names_another_commit_dispatches_nothing(tmp_path):
    done, state = _dispatch(tmp_path, {"refs/heads/trunk": TRUNK, f"refs/tags/nightly-candidate/{PIN}": TRUNK})
    assert done.returncode != 0 and "dispatched" not in state
