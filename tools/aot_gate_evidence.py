#!/usr/bin/env python3
"""Prove the honua-server image trunk pins and run both AOT gates on that proof."""
from __future__ import annotations

from pathlib import Path
import sys
from typing import NamedTuple

import yaml

import nightly_receipts as receipts
import promise_dispatch

TRUNK = 'refs/heads/trunk'
REFUSED = {401, 403, 404}


class Workflow(NamedTuple):
    repository: str
    name: str
    timeout_seconds: int


PROOF = Workflow('honua-io/honua-server', 'rc2-rigor-producers.yml', 5400)
GATE_TIMEOUT_SECONDS = 2700
PROOF_ARTIFACTS = {
    'gate-rc2-aot-regression.yml': ('rc2-rigor-aot-regression', 'aot-multiarch-regression-proof.json'),
    'gate-rc2-aot-soak.yml': ('rc2-rigor-aot-soak', 'proofs/aot-memory-soak-proof.json'),
}


def candidate_inputs(manifest: Path) -> dict[str, str]:
    pins, lock_digest, problem = promise_dispatch.resolve(manifest)
    if problem:
        raise ValueError(problem)
    return {'server_sha': pins['server_sha'], 'server_digest': pins['server_digest'],
            'platform_lock_digest': lock_digest}


def architecture_digests(manifest: Path) -> dict[str, str]:
    server = yaml.safe_load(manifest.read_text(encoding='utf-8'))['components']['honua-server']
    return {f'{arch}_digest': server['platformDigests'][arch] for arch in ('amd64', 'arm64')}


def start(api, workflow: Workflow, inputs: dict[str, str]) -> int:
    try:
        run_id = receipts.dispatch(api, workflow.repository, workflow.name, TRUNK, inputs)
    except receipts.ApiError as error:
        if error.status not in REFUSED:
            raise
        raise PermissionError(f'RELEASE_GH_TOKEN could not start {workflow.repository} {workflow.name} ({error}); '
                              'it needs Actions write access to that repository') from error
    print(f'{workflow.name}: https://github.com/{workflow.repository}/actions/runs/{run_id}', flush=True)
    receipts.dispatched_run(api, workflow.repository, run_id)
    return run_id


def require_success(api, workflow: Workflow, run_id: int) -> None:
    run = receipts.wait_for_run(api, workflow.repository, run_id, timeout=workflow.timeout_seconds)
    receipts.verify_run(run, run_id=run_id, workflow=workflow.name, head_branch='trunk')
    if run.get('conclusion') != 'success':
        raise LookupError(f"{workflow.repository} {workflow.name} run {run_id} concluded {run.get('conclusion')!r}")


def refresh(api, manifest: Path) -> None:
    """A failed proof starts no gate; both gates finish before either failure is raised."""
    candidate = candidate_inputs(manifest)
    proof_run = start(api, PROOF, {**candidate, **architecture_digests(manifest)})
    require_success(api, PROOF, proof_run)
    gate_runs = {}
    for name, (artifact, proof_file) in PROOF_ARTIFACTS.items():
        gate = Workflow(promise_dispatch.REPO, name, GATE_TIMEOUT_SECONDS)
        gate_runs[gate] = start(api, gate, {**candidate, 'source_run_id': str(proof_run),
                                            'artifact_name': artifact, 'proof_file': proof_file})
    failures = []
    for gate, run_id in gate_runs.items():
        try:
            require_success(api, gate, run_id)
        except (LookupError, RuntimeError, TimeoutError) as error:
            failures.append(str(error))
    if failures:
        raise LookupError('; '.join(failures))


def main() -> int:
    try:
        refresh(receipts.Gh(), promise_dispatch.ROOT / 'platform-manifest.yaml')
    except (KeyError, LookupError, OSError, RuntimeError, ValueError) as error:
        print(f'::error::AOT gate evidence was not refreshed: {error}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
