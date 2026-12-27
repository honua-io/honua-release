"""Regression tests for tools/validate_compatibility_ledger.py."""
from __future__ import annotations

import copy
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_inspect
import validate_compatibility_ledger as vcl


def _minimal_ledger() -> tuple[str, dict]:
    lock = {
        "schemaVersion": "platform-lock.v1",
        "platformVersion": "2026.1.0",
        "contractRevision": "2026-08-01",
        "components": {
            "honua-server": {
                "repo": "honua-io/honua-server",
                "sha": "a" * 40,
                "artifacts": [
                    {
                        "kind": "image",
                        "ref": "ghcr.io/honua-io/honua-server",
                        "digest": "sha256:" + "1" * 64,
                    }
                ],
            }
        },
    }
    digest = release_inspect.canonical_digest(lock)
    ledger = {
        "ledgerVersion": "compatibility-ledger.v1",
        "platformLocks": {
            digest: {
                "platformLock": lock,
                "releaseArtifacts": [{"component": "honua-server", "artifactIndex": 0}],
            }
        },
        "componentReleases": {"honua-server": [digest]},
        "upgradeEdges": [],
        "experimentalExclusions": [],
    }
    return digest, ledger


def test_rejects_bool_and_negative_artifact_index():
    digest, base = _minimal_ledger()
    for bad_index in (True, False, -1, 1, "0"):
        ledger = copy.deepcopy(base)
        ledger["platformLocks"][digest]["releaseArtifacts"][0]["artifactIndex"] = bad_index
        errors = vcl.validate(ledger)
        assert any("releaseArtifacts[0]" in err for err in errors), (bad_index, errors)


def test_rejects_malformed_collections_and_non_dict_root():
    assert vcl.validate([])  # type: ignore[arg-type]
    digest, base = _minimal_ledger()
    ledger = copy.deepcopy(base)
    ledger["platformLocks"][digest]["releaseArtifacts"] = ["bad"]
    assert any("releaseArtifacts[0]" in err for err in vcl.validate(ledger))

    ledger = copy.deepcopy(base)
    ledger["upgradeEdges"] = ["bad"]
    assert any("upgradeEdges[0]" in err for err in vcl.validate(ledger))

    ledger = copy.deepcopy(base)
    ledger["componentReleases"]["honua-server"] = digest  # string instead of list
    assert any("componentReleases.honua-server" in err for err in vcl.validate(ledger))

    ledger = copy.deepcopy(base)
    ledger["componentReleases"]["honua-server"] = [digest, digest]  # duplicate
    assert any("componentReleases.honua-server" in err for err in vcl.validate(ledger))
