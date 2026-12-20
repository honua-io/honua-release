"""Every evidence class promotion readiness requires has a producer the fetcher trusts, and that producer uploads it."""
import pytest

import check_promotion_readiness as readiness
import collect_update_rollback as collector
import fetch_promotion_evidence as fetcher
import workflow_artifacts as artifacts

UNPRODUCED = frozenset({'genuine-model-journey', 'cite', 'update-rollback'})
UNPRODUCED_REASON = 'promotion refuses this class until a producer uploads it or a ruling retires it'


def uploading_producers(name: str) -> set[str]:
    """The allowlisted producer workflows whose runs can upload this class's receipt artifact."""
    workflows = fetcher.RECEIPT_PRODUCERS.get(name, ((), ()))[0]
    artifact = fetcher.RECEIPT_ARTIFACT.format(name)
    return {path for path in workflows
            if artifact in {upload.name for upload in artifacts.run_uploads(artifacts.ROOT / path)}}


def collector_accepts_qualification(tmp_path) -> bool:
    """A qualification run reaches its cell evidence instead of being refused for its mode."""
    with pytest.raises(collector.ProofError) as refused:
        collector.collect(tmp_path, None, None, 'qualification', '1', '1')
    return 'per GA cell' in str(refused.value)


def _param(name: str):
    marks = [pytest.mark.xfail(strict=True, reason=UNPRODUCED_REASON)] if name in UNPRODUCED else []
    return pytest.param(name, marks=marks, id=name)


@pytest.mark.parametrize('name', [_param(name) for name in sorted(readiness.EVIDENCE_CLASSES)])
def test_a_required_class_has_a_trusted_producer_that_uploads_its_receipt(name, tmp_path):
    assert uploading_producers(name)
    if name == 'update-rollback':
        assert collector_accepts_qualification(tmp_path)


def test_the_unproduced_classes_are_required_classes():
    assert UNPRODUCED <= set(readiness.EVIDENCE_CLASSES)
