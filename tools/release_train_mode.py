#!/usr/bin/env python3
"""Refuse ambiguous release preparation and record its nonqualifying result."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlparse


def validate(env):
    preparing = env.get('FREEZE_ONLY') == 'true'
    if preparing:
        if (env.get('DRY_RUN') != 'false' or env.get('NIGHTLY') == 'true' or
                env.get('CANDIDATE_REF') or env.get('GITHUB_EVENT_NAME') != 'workflow_dispatch' or
                env.get('GITHUB_REF') != 'refs/heads/trunk' or
                env.get('GITHUB_REPOSITORY') != 'honua-io/honua-release' or
                env.get('GITHUB_WORKFLOW_REF') != 'honua-io/honua-release/.github/workflows/release-train.yml@refs/heads/trunk'):
            raise ValueError('Preparation requires the actual protected trunk dispatch, current source inputs and dry_run=false')
    else:
        if (env.get('LAUNCH_STACK_RUN_ID') or env.get('RUNS_ITSELF_RUN_ID')) and env.get('DRY_RUN') == 'true':
            raise ValueError('Launch Stack and Runs-Itself qualification evidence requires dry_run=false')
        capacity_url = urlparse(env.get('CAPACITY_RECEIPT_URL', ''))
        if capacity_url.scheme != 'https' or not capacity_url.netloc:
            raise ValueError('CAPACITY_RECEIPT_URL is required for the full release train')
        dr_url_raw = env.get('DR_RECEIPT_URL', '')
        dr_run_id = env.get('DR_PRODUCER_RUN_ID', '')
        if dr_url_raw:
            dr_url = urlparse(dr_url_raw)
            if dr_url.scheme != 'https' or not dr_url.netloc:
                raise ValueError('DR_RECEIPT_URL must be an https URL for the full release train')
        elif not dr_run_id.isascii() or not dr_run_id.isdigit():
            raise ValueError('DR_RECEIPT_URL or numeric DR_PRODUCER_RUN_ID is required for the full release train')
    return preparing


def preparation_receipt(lock_path):
    data = Path(lock_path).read_bytes()
    lock = json.loads(data)
    if lock.get('dryRun') is True or lock.get('platform', {}).get('status') != 'rc':
        raise ValueError('Preparation requires an actual RC qualification input lock')
    if Path(lock_path).with_name('platform-lock.sigstore.json').exists():
        raise ValueError('Preparation must not carry a release lock signature')
    return {'schema': 'honua.candidate-preparation/v1', 'qualification': False,
            'qualificationGates': 'not-run', 'releasePublished': False,
            'qualificationLockDigest': 'sha256:'+hashlib.sha256(data).hexdigest(),
            'authentication': 'signed-inputs-and-exact-qualification-regeneration'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preparation-receipt', type=Path)
    args = parser.parse_args()
    if args.preparation_receipt:
        result = preparation_receipt(args.preparation_receipt.with_name('platform-lock.json'))
        args.preparation_receipt.write_text(json.dumps(result, sort_keys=True)+'\n')
    else:
        preparing = validate(os.environ)
        print('Candidate preparation only; qualification remains pending.' if preparing else 'Full release train requested.')


if __name__ == '__main__':
    main()
