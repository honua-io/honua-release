#!/usr/bin/env python3
"""Live Launch Stack drills, one step per command so that a workflow can renew its credentials between them.

restore: install the candidate, snapshot its database, restore into a second stack the way a customer does, start the
candidate on it and compare. upgrade: install the earlier release, move to the candidate's template and image and back
while reading.
Every step adds what it measured to one journal, and the proof is built from that journal after the teardown.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
import json
import os
from pathlib import Path
import sys
from typing import Any

from cfn_drill_proof import candidate_from_manifest
from cfn_drill_runs import (
    require_live_credentials,
    restore_proof,
    return_to_earlier_release,
    seed,
    upgrade_proof,
    upgrade_to_candidate,
    verify_restored,
)
from cfn_drill_stacks import (
    Drill,
    create_restored,
    create_source,
    open_restored,
    run_restore_steps,
    snapshot_source,
    stack_names,
    tear_down,
)
from drill_service import SESSION_COOKIE
from gate_stack_session import USER_AGENT, Operator, StackSession, sign_in_when_available
from launch_stack_aws import AwsCliAdapter
from launch_stack_observations import require
from live_failure_evidence import collect_install
from live_failure_stack import Journal, attempt, export_stack_url, find_stack
from live_failure_suite.assertions import redact_value
from live_failure_suite.service_api import ServiceApi, http_sender
from live_failure_suite.waiting import Clock
from native_ecs_attempt import RetryableStackRead
from runs_itself_install import InstallConfig

JOURNAL_FILE = "drill.json"
# A stack's id holds the account number and its address is a live host; the measurements leave the job as an artifact.
PRIVATE_FACTS = frozenset({"id", "url"})
PROOF_FILE = "cfn-upgrade-dr-proof.json"
PROOFS = {"restore": restore_proof, "upgrade": upgrade_proof}
OPERATOR_VARIABLES = ("HONUA_GATE_OPERATOR_USERNAME", "HONUA_GATE_OPERATOR_PASSWORD", "HONUA_GATE_IDP_ORIGIN")

Step = Callable[[Drill, argparse.Namespace], None]


def service(drill: Drill, role: str, key_variable: str = "HONUA_GATE_STACK_KEY") -> ServiceApi:
    return ServiceApi(drill.facts(role)["url"], os.environ[key_variable], http_sender())


def install_step(drill: Drill, _args: argparse.Namespace) -> None:
    create_source(drill, dict(os.environ))
    export_stack_url(drill.facts("source")["url"])


def seed_step(drill: Drill, _args: argparse.Namespace) -> None:
    seed(drill, service(drill, "source"))


def keep_session_step(drill: Drill, args: argparse.Namespace) -> None:
    """Sign in to the source and keep the session outside the evidence, to try it on the restored server later."""
    import requests

    def open_stack() -> StackSession:
        session = requests.Session()
        session.headers["User-Agent"] = USER_AGENT
        return StackSession(session, drill.facts("source")["url"])

    stack, _ = sign_in_when_available(Operator(*(os.environ[name] for name in OPERATOR_VARIABLES)), open_stack)
    kept = stack.session.cookies.get(SESSION_COOKIE)
    require(bool(kept), "the sign-in left no session")
    require_live_credentials(service(drill, "source"), kept)
    args.session_file.write_text(kept, encoding="utf-8")


def restore_step(drill: Drill, _args: argparse.Namespace) -> None:
    create_restored(drill, dict(os.environ))
    export_stack_url(drill.facts("restored")["url"])


def verify_step(drill: Drill, args: argparse.Namespace) -> None:
    old = (os.environ["HONUA_DRILL_SOURCE_KEY"], os.environ["HONUA_DRILL_SOURCE_KEY_ID"],
           args.session_file.read_text(encoding="utf-8"))
    verify_restored(drill, service(drill, "restored"), old)


def upgrade_step(drill: Drill, _args: argparse.Namespace) -> None:
    upgrade_to_candidate(drill, service(drill, "source"))


def roll_back_step(drill: Drill, _args: argparse.Namespace) -> None:
    return_to_earlier_release(drill, service(drill, "source"))


def evidence_step(drill: Drill, args: argparse.Namespace) -> None:
    """Keep what each install said about itself; one that was never created has nothing to say."""
    for role in ("source", "restored"):
        facts = {**drill.facts(role), "name": drill.name(role)}
        problems = attempt(facts, lambda facts=facts: find_stack(drill.aws, facts))
        if facts.get("id"):
            collect_install(drill.aws, lambda facts=facts: facts["id"], args.out / role)
        elif problems:
            print(f"::warning::{redact_value('; '.join(problems))}")


def measurements_step(drill: Drill, args: argparse.Namespace) -> None:
    """Write the journal without what must stay in this job; the teardown finds the stacks by their names."""
    kept = Journal(args.out / JOURNAL_FILE)
    for role, facts in drill.journal.stacks.items():
        kept.record(role, **{name: value for name, value in facts.items() if name not in PRIVATE_FACTS})


def tear_down_step(drill: Drill, args: argparse.Namespace) -> None:
    left = [redact_value(problem) for problem in tear_down(drill, args.role)]
    drill.journal.record(f"teardown-{args.role}", left=left)
    require(not left, "left behind: " + "; ".join(left))


def proof_step(drill: Drill, args: argparse.Namespace) -> None:
    proof = PROOFS[args.drill](drill, candidate_from_manifest(args.manifest, args.platform_lock_digest))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / PROOF_FILE).write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")


STEPS: dict[str, Step] = {
    "install": install_step, "seed": seed_step, "keep-session": keep_session_step,
    "snapshot": lambda drill, _args: snapshot_source(drill), "restore": restore_step,
    "restore-steps": lambda drill, _args: run_restore_steps(drill), "open": lambda drill, _args: open_restored(drill),
    "verify-restored": verify_step, "upgrade": upgrade_step, "roll-back": roll_back_step, "collect-evidence": evidence_step,
    "measurements": measurements_step,
    "tear-down": tear_down_step, "proof": proof_step}


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    environ = os.environ
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=tuple(STEPS))
    parser.add_argument("--run-id", default=environ.get("GITHUB_RUN_ID", ""))
    parser.add_argument("--attempt", default=environ.get("HONUA_DRILL_ATTEMPT") or environ.get("GITHUB_RUN_ATTEMPT") or "1")
    parser.add_argument("--journal-dir", type=Path, default=Path(environ.get("RUNNER_TEMP", ".")) / "gate-stack")
    parser.add_argument("--image", default=environ.get("HONUA_DRILL_IMAGE", ""), help="digest-pinned server image")
    parser.add_argument("--harness", type=Path, default=Path("harness"),
                        help="install, upgrade: checkout of the installer commit whose template to publish")
    parser.add_argument("--session-file", type=Path, help="keep-session, verify-restored: the source's old session")
    parser.add_argument("--role", choices=tuple(stack_names("")), help="tear-down: which stack, in this order")
    parser.add_argument("--drill", choices=tuple(PROOFS), help="proof: which drill ran")
    parser.add_argument("--manifest", type=Path, default=Path("platform-manifest.yaml"), help="proof: the candidate")
    parser.add_argument("--platform-lock-digest", default="", help="proof: the candidate's lock")
    parser.add_argument("--out", type=Path, help="collect-evidence, measurements, proof: directory to write to")
    return parser.parse_args(argv)


def open_drill(args: argparse.Namespace, aws: Any = None) -> Drill:
    config = InstallConfig(
        run_id=args.run_id, attempt=args.attempt, image=args.image, harness_dir=args.harness,
        journal_dir=args.journal_dir, cfn_role_arn=os.environ.get("HONUA_GATE_CFN_ROLE_ARN", ""),
        admin_email=os.environ.get("HONUA_GATE_ADMIN_EMAIL", ""))
    return Drill(config, aws or AwsCliAdapter(config), Journal(args.journal_dir / JOURNAL_FILE), Clock())


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    os.umask(0o077)
    try:
        STEPS[args.command](open_drill(args), args)
    except (RetryableStackRead, RuntimeError, ValueError, OSError, KeyError, TypeError) as error:
        print(f"::error::drill {args.command}: {redact_value(f'{type(error).__name__}: {error}')}", file=sys.stderr)
        return 1
    print(f"drill {args.command}: done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
