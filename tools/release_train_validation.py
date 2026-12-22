#!/usr/bin/env python3
"""Decide whether honua-server's release-train manifest holds passing evidence for every signal and surface.

honua-server's `release-bundle.yml` builds the manifest (`scripts/release/build-release-manifest.sh`) and publishes
only on the verdict `pass`. The exit code says whether a verdict was reached; the verdict is in the bundle.

  python3 tools/release_train_validation.py --manifest honua-<id>.json --out release-validation-bundle.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

BUNDLE_SCHEMA = 'honua.release-train-validation/v1'
PASS, FAIL = 'pass', 'fail'
SIGNAL_GROUPS = ('releaseGates', 'repositoryLanes', 'releaseLaneCriteria')
CROSS_CUTTING = 'cross-cutting'
SURFACES = {
    'server': ('honua-server',),
    'sdk': ('honua-sdk-dotnet', 'honua-sdk-js', 'honua-sdk-python', 'honua-mobile', 'geospatial-grpc'),
    'admin': ('honua-console',),
    'terraform': ('honua-iac',),
}
COMMIT = re.compile(r'[0-9a-f]{40}')
IMAGE_DIGEST = re.compile(r'sha256:[0-9a-f]{64}')


def _surface(repository: object) -> str:
    name = str(repository or '').removeprefix('honua-io/')
    return next((surface for surface, names in SURFACES.items() if name in names), 'other')


def _reasons(signal: dict) -> list[str]:
    """Why the signal is blocked. An approved waiver does not make missing evidence pass."""
    blockers = signal.get('blockers') or []
    reasons = [str(blocker.get('reason') or 'blocked') if isinstance(blocker, dict) else str(blocker) for blocker in blockers]
    if signal.get('evidenceState') != 'passed' and not reasons:
        reasons = [f'evidence is {signal.get("evidenceState")!r} and no blocker says why']
    return reasons


def _signal_check(group: str, signal: dict) -> dict:
    surface = CROSS_CUTTING if group == 'releaseLaneCriteria' else _surface(signal.get('owningRepo'))
    return {'id': str(signal.get('id')), 'surface': surface, 'reasons': _reasons(signal)}


def _image_check(candidate: dict) -> dict:
    image = candidate.get('image') or {}
    reasons = _reasons(image)
    if not COMMIT.fullmatch(str(candidate.get('ref'))):
        reasons.append('the candidate names no server commit')
    if not image.get('repository') or not image.get('tag') or not IMAGE_DIGEST.fullmatch(str(image.get('digest'))):
        reasons.append('the candidate image has no repository, tag and digest')
    return {'id': 'candidate-image', 'surface': 'server', 'reasons': reasons}


def _group_problems(manifest: dict) -> list[dict]:
    """A group with no signal at all would otherwise pass by saying nothing."""
    return [{'id': group, 'surface': CROSS_CUTTING, 'reasons': ['the manifest records no signal of this kind']}
            for group in SIGNAL_GROUPS if not manifest.get(group)]


def validate(manifest: dict) -> dict:
    signals = [_signal_check(group, signal) for group in SIGNAL_GROUPS for signal in manifest.get(group) or []]
    uncovered = [{'id': f'{surface}-surface', 'surface': surface, 'reasons': [f'no signal of the {surface} surface passed']}
                 for surface in SURFACES
                 if not any(signal['surface'] == surface and not signal['reasons'] for signal in signals)]
    checks = [*signals, _image_check(manifest.get('candidate') or {}), *_group_problems(manifest), *uncovered]
    return {'schema': BUNDLE_SCHEMA, 'releaseId': manifest.get('releaseId'), 'channel': manifest.get('channel'),
            'observedAt': manifest.get('observedAt'), 'candidate': manifest.get('candidate'),
            'verdict': FAIL if any(check['reasons'] for check in checks) else PASS,
            'requiredSurfaces': list(SURFACES),
            'checks': [check | {'status': 'blocked' if check['reasons'] else 'passed'} for check in checks]}


def render_markdown(bundle: dict) -> str:
    lines = [f'Verdict: **{bundle["verdict"]}**', '', '| Surface | Check | Status | Reason |', '|---|---|---|---|']
    for check in bundle['checks']:
        reason = ' '.join('; '.join(check['reasons']).replace('|', '/').split())
        lines.append(f'| {check["surface"]} | {check["id"]} | {check["status"]} | {reason} |')
    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        bundle = validate(json.loads(arguments.manifest.read_bytes()))
    except (OSError, ValueError, AttributeError, TypeError) as error:
        print(f'::error::release train validation: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    arguments.out.write_text(json.dumps(bundle, indent=2) + '\n', encoding='utf-8')
    print(render_markdown(bundle))
    return 0


if __name__ == '__main__':
    sys.exit(main())
