"""Which server image a conformance suite tested, and when, as the job observed it and not as the lock says it."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from parameter_package_results import read_optional_json

SCHEMA = 'honua.other-conformance-provenance/v1'
FILE_NAME = 'suite-provenance.json'
SUITE_IDS = ('edr', 'coveragejson', 'geotiff', 'cng', 'ogc-api-building-block', 'ogc-api-maps')
TIME_FORMAT = '%Y-%m-%dT%H:%M:%SZ'


@dataclass(frozen=True)
class CandidatePin:
    lock_sha256: str
    source_sha: str
    image_digest: str
    image_ref: str


@dataclass(frozen=True)
class ObservedImage:
    """`observed_at` is before the suite starts, so that the evidence is never younger than its tests."""
    image_ref: str
    digest: str
    revision: str
    observed_at: str


@dataclass(frozen=True)
class SuiteProvenance:
    image_digest: str
    observed_at: str


def _is_time(text: object) -> bool:
    try:
        return datetime.strptime(str(text), TIME_FORMAT).replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc)
    except ValueError:
        return False


def write_suite_provenance(pin: CandidatePin, suite: str, observed: ObservedImage) -> dict:
    if suite not in SUITE_IDS:
        raise ValueError(f'Unknown conformance suite: {suite}')
    if observed.digest != pin.image_digest or observed.revision != pin.source_sha:
        raise ValueError(f'{suite}: observed {observed.digest}@{observed.revision} differs from locked {pin.image_digest}@{pin.source_sha}')
    if not observed.image_ref.endswith(f'@{pin.image_digest}'):
        raise ValueError(f'{suite}: image ref {observed.image_ref!r} does not pin {pin.image_digest}')
    if not _is_time(observed.observed_at):
        raise ValueError(f'{suite}: {observed.observed_at!r} is not a past time in UTC')
    return {
        'schema': SCHEMA, 'suite': suite, 'candidateLockSha256': pin.lock_sha256, 'serverImage': observed.image_ref,
        'imageDigest': observed.digest, 'sourceSha': observed.revision, 'observedAt': observed.observed_at,
    }


def read_suite_provenance(suite_dir: Path, suite: str, pin: CandidatePin) -> SuiteProvenance | None:
    """What the suite's job observed, or None when it observed nothing or another candidate."""
    found = read_optional_json(suite_dir / FILE_NAME)
    expected = {'schema': SCHEMA, 'suite': suite, 'candidateLockSha256': pin.lock_sha256,
                'imageDigest': pin.image_digest, 'sourceSha': pin.source_sha}
    if found is None or any(found.get(name) != value for name, value in expected.items()) or not _is_time(found.get('observedAt')):
        return None
    return SuiteProvenance(found['imageDigest'], found['observedAt'])
