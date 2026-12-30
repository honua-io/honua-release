"""A digest of the plan, the report and every file the trials of a campaign left, so that a later change shows."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

SEAL = 'trial-digests.json'
SEALED_DIRECTORIES = ('trials', 'crashed')
PLAN, REPORT = 'campaign.json', 'report.json'


def _digests(campaign: Path) -> dict[str, str]:
    paths = [campaign / PLAN, campaign / REPORT, *(path for name in SEALED_DIRECTORIES for path in sorted((campaign / name).rglob('*')))]
    return {str(path.relative_to(campaign)): _sha256(path.read_bytes()) for path in paths if path.is_file()}


def _sha256(content: bytes) -> str:
    return 'sha256:' + hashlib.sha256(content).hexdigest()


def seal_campaign(campaign: Path) -> None:
    (campaign / SEAL).write_text(json.dumps(_digests(campaign), indent=1) + '\n', encoding='utf-8')


def break_seal(campaign: Path) -> None:
    """Before more trials run, so that an interrupted retry leaves an unsealed campaign and not a wrong seal."""
    (campaign / SEAL).unlink(missing_ok=True)


def require_unchanged(campaign: Path) -> str | None:
    """One digest of the plan and the trials, to be kept elsewhere, or None for a campaign that never finished."""
    seal = campaign / SEAL
    if not seal.is_file():
        return None
    recorded, found = json.loads(seal.read_bytes()), _digests(campaign)
    if changed := sorted(name for name in recorded.keys() | found.keys() if recorded.get(name) != found.get(name)):
        raise SystemExit(f'{campaign}: changed after the trials ended: {", ".join(changed[:5])}')
    return _sha256(json.dumps({name: digest for name, digest in recorded.items() if name != REPORT}).encode())
