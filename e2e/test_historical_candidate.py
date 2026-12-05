"""Limit the historical Development fixture to the server used by published receipts."""
from pathlib import Path

import pytest

from historical_candidate import env_file

SERVER = "ghcr.io/honua-io/honua-server"
DIGEST = "sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2"


@pytest.mark.parametrize("tag", ["", ":nightly-aot-786dc6e"])
def test_exact_published_receipt_gets_disposable_development_fixture(tag):
    fixture = Path(env_file(f"{SERVER}{tag}@{DIGEST}"))
    assert fixture.is_absolute()
    assert fixture.is_file()


@pytest.mark.parametrize("image", [
    f"{SERVER}:nightly-aot-786dc6e",
    f"{SERVER}@sha256:{'0' * 64}",
    f"ghcr.io/another-owner/honua-server@{DIGEST}",
    f"{SERVER}-production@{DIGEST}",
    "",
])
def test_other_repository_floating_or_current_candidate_gets_no_fixture(image):
    assert env_file(image) == ""
