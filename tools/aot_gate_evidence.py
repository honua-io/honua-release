#!/usr/bin/env python3
"""Prove the honua-server image trunk pins and run both AOT gates on that proof."""
from __future__ import annotations

from pathlib import Path
import sys
import time

import yaml

import nightly_receipts as receipts
import promise_dispatch

SERVER_REPO = 'honua-io/honua-server'
PROOF_WORKFLOW = 'rc2-rigor-producers.yml'
TRUNK = 'refs/heads/trunk'
PROOF_TIMEOUT_SECONDS = 5400
GATE_TIMEOUT_SECONDS = 2700
REFUSED = {401, 403, 404}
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


def start(api, repository: str, workflow: str, inputs: dict[str, str]) -> int:
    try:
        run_id = receipts.dispatch(api, repository, workflow, TRUNK, inputs)
    except receipts.ApiError as error:
        if error.status not in REFUSED:
            raise
        raise PermissionError(f'RELEASE_GH_TOKEN could not start {repository} {workflow} ({error}); '
                              'it needs Actions write access to that repository') from error
    print(f'{workflow}: https://github.com/{repository}/actions/runs/{run_id}', flush=True)
    receipts.dispatched_run(api, repository, run_id)
    return run_id


def require_success(api, repository: str, workflow: str, run_id: int, timeout: int, sleep=time.sleep) -> None:
    run = receipts.wait_for_run(api, repository, run_id, timeout=timeout, sleep=sleep)
    receipts.verify_run(run, run_id=run_id, workflow=workflow, head_branch='trunk')
    if run.get('conclusion') != 'success':
        raise LookupError(f"{repository} {workflow} run {run_id} concluded {run.get('conclusion')!r}")


def refresh(api, manifest: Path, sleep=time.sleep) -> dict[str, int]:
    """Run id per gate. A failed proof dispatches no gate; both gates finish before either failure is raised."""
    candidate = candidate_inputs(manifest)
    proof = start(api, SERVER_REPO, PROOF_WORKFLOW, {**candidate, **architecture_digests(manifest)})
    require_success(api, SERVER_REPO, PROOF_WORKFLOW, proof, PROOF_TIMEOUT_SECONDS, sleep)
    gates = {}
    for workflow, (artifact, proof_file) in PROOF_ARTIFACTS.items():
        inputs = {**candidate, 'source_run_id': str(proof), 'artifact_name': artifact, 'proof_file': proof_file}
        gates[workflow] = start(api, promise_dispatch.REPO, workflow, inputs)
    failures = []
    for workflow, run_id in gates.items():
        try:
            require_success(api, promise_dispatch.REPO, workflow, run_id, GATE_TIMEOUT_SECONDS, sleep)
        except (LookupError, RuntimeError, TimeoutError) as error:
            failures.append(str(error))
    if failures:
        raise LookupError('; '.join(failures))
    return gates


def main() -> int:
    try:
        refresh(receipts.Gh(), promise_dispatch.ROOT / 'platform-manifest.yaml')
    except (KeyError, LookupError, OSError, RuntimeError, TimeoutError, ValueError) as error:
        print(f'::error::AOT gate evidence was not refreshed: {error}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
