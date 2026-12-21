"""Every evidence class promotion readiness requires has a producer the fetcher trusts, and that producer uploads it."""
import pytest

import check_promotion_readiness as readiness
import fetch_promotion_evidence as fetcher
import workflow_artifacts as artifacts


def uploading_producers(name: str) -> set[str]:
    """The allowlisted producer workflows whose runs can upload this class's receipt artifact."""
    workflows = fetcher.RECEIPT_PRODUCERS.get(name, ((), ()))[0]
    artifact = fetcher.RECEIPT_ARTIFACT.format(name)
    return {path for path in workflows
            if artifact in {upload.name for upload in artifacts.run_uploads(artifacts.ROOT / path)}}


@pytest.mark.parametrize('name', sorted(readiness.EVIDENCE_CLASSES))
def test_a_required_class_has_a_trusted_producer_that_uploads_its_receipt(name):
    assert uploading_producers(name)


def test_the_fetcher_trusts_a_producer_for_exactly_the_required_classes():
    assert set(fetcher.RECEIPT_PRODUCERS) == set(readiness.EVIDENCE_CLASSES)
