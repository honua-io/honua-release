#!/usr/bin/env python3
"""Run the gate tools' own requests against a disposable server and compare its answers with the recorded ones.

`check` fails when a tool reads something else out of the server than out of the recording the unit tests use, or when
a stand-in server of those tests answers what this server does not. `record` writes the recordings anew.
The server must be empty and reachable over HTTPS (E2E_HTTPS=on e2e/harness/boot.sh up); its layers are removed again,
except the drill's.
"""
from __future__ import annotations

import argparse
from functools import partial
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e/harness/lib"))

from human_approval import HumanSession  # noqa: E402
from drill_service import SESSION_COOKIE  # noqa: E402
from gate_tool_replay.recordings import load, save  # noqa: E402
from gate_tool_replay.refused_input import public_layer  # noqa: E402
from gate_tool_replay.scenarios import SCENARIOS, Install, recorded_run  # noqa: E402
from gate_tool_replay.standins import standin_problems  # noqa: E402
from live_failure_suite.service_api import API_KEYS_PATH, ServiceApi  # noqa: E402
from live_failure_suite.waiting import Clock  # noqa: E402

POLL_SECONDS = 0.5


def quick_clock() -> Clock:
    """The tools wait seconds between two looks at a cloud install; a server on this machine answers sooner."""
    return Clock(sleep=lambda seconds: time.sleep(min(seconds, POLL_SECONDS)))


def live_install(base: str, cafile: str, password: str) -> Install:
    import requests
    sender = requests.Session()
    sender.verify = cafile
    api = ServiceApi(base, password, sender.request)
    session = HumanSession(base, cafile)
    session.sign_in(password)
    minted = api.request("POST", API_KEYS_PATH, json={"name": "replay-old", "permissions": ["admin"]})
    clock = quick_clock()
    return Install(api, clock, session.cookies[SESSION_COOKIE], (minted["key"], str(minted["apiKey"]["id"])),
                   partial(public_layer, api, clock, cafile))


def replayed(command: str, name: str, install: Install, password: str) -> list[str]:
    """Run one scenario; what is wrong with its answers, or with what the tool made of them."""
    reading, recorder = recorded_run(name, install)
    if command == "record":
        save(name, recorder.document(reading, (password, install.session, install.old_key[0])))
        return []
    recorded = load(name).reading
    read = [] if reading == recorded else [f"the tool reads {json.dumps(reading)}, recorded was {json.dumps(recorded)}"]
    return read + standin_problems(name, recorder.exchanges)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "record"))
    parser.add_argument("--base", default=os.environ.get("E2E_HTTPS_BASE", "https://localhost:8444"))
    parser.add_argument("--cafile", required=True)
    args = parser.parse_args(argv)
    password = os.environ["HONUA_ADMIN_PASSWORD"]
    install = live_install(args.base, args.cafile, password)
    problems = []
    for name in SCENARIOS:
        try:
            problems += [f"{name}: {problem}" for problem in replayed(args.command, name, install, password)]
        except (RuntimeError, ValueError, KeyError, StopIteration, OSError) as error:
            problems.append(f"{name}: {type(error).__name__}: {error}")
    for problem in problems:
        print(f"::error::{problem}")
    print(f"{args.command}: {len(SCENARIOS)} scenarios, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
