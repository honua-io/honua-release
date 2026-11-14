import copy
import json
from pathlib import Path

import pytest

from protocol_producer_context import context

ROOT = Path(__file__).resolve().parents[1]
CATALOG = json.loads((ROOT / 'certification/protocol-certification-requirements.v1.json').read_text())
PRODUCER = next(row for row in CATALOG['production']['producers'] if row['producer'] == 'honua-server-cite')
PIN = CATALOG['source_revisions']['server-certification']['commit']
CANDIDATE = {'server_sha': PIN, 'image_digest': 'sha256:' + 'b' * 64, 'cut_at': '2026-10-13T00:00:00Z'}


@pytest.mark.parametrize('name', ['honua-server-cite', 'honua-server-cng'])
def test_context_preserves_exact_governed_fields_and_candidate(name):
    producer = next(row for row in CATALOG['production']['producers'] if row['producer'] == name)
    value = json.loads(context(CATALOG, producer, CANDIDATE, PIN))
    assert value['requirements_revision'] == CATALOG['revision']
    assert value['producer_source_sha'] == PIN
    assert value['candidate'] == {'source_sha': PIN, 'image_digest': CANDIDATE['image_digest'], 'cut_at': CANDIDATE['cut_at']}
    assert len(value['requirements']) == producer['cells']
    assert {row['client_lane'] for row in value['requirements']} <= set(producer['client_lanes'])
    for row in value['requirements']:
        original = next(r for r in CATALOG['requirements'] if all(r[k] == row[k] for k in ('surface', 'operation', 'canonical_client', 'client_version', 'deployment_target')))
        assert row == {key: original[key] for key in row}


def test_cng_context_is_preflighted_at_candidate_pin_before_any_dispatch(monkeypatch):
    import nightly_receipts
    catalog = copy.deepcopy(CATALOG)
    producer = next(row for row in catalog['production']['producers'] if row['producer'] == 'honua-server-cng')
    catalog['production']['producers'] = [producer]
    candidate = {**CANDIDATE, 'server_image': 'ghcr.io/honua-io/honua-server@' + CANDIDATE['image_digest']}
    monkeypatch.setattr(nightly_receipts, 'protocol_candidate', lambda _: candidate)
    contracts = []

    def contract(*args):
        _api, repository, workflow, pin, inputs = args
        contracts.append((repository, workflow, pin, inputs))
        return ['workflow does not accept requirements_context']

    def refuse_api(*_args):
        pytest.fail('dispatch must not reach GitHub before every input contract passes')

    monkeypatch.setattr(nightly_receipts, 'input_contract_problems', contract)
    with pytest.raises(LookupError, match='nothing was dispatched'):
        nightly_receipts.dispatch_protocol(refuse_api, catalog, {}, 'night-context-test')
    assert len(contracts) == 1
    repository, workflow, pin, inputs = contracts[0]
    assert (repository, workflow, pin) == ('honua-io/honua-server', 'cng-conformance.yml', PIN)
    value = json.loads(inputs['requirements_context'])
    assert value['producer'] == 'honua-server-cng'
    assert value['candidate']['source_sha'] == PIN
    assert len(value['requirements']) == producer['cells']


@pytest.mark.parametrize('mutation', ['duplicate', 'missing', 'wrong-workflow', 'unknown-tier', 'oversize'])
def test_context_refuses_invalid_denominator_before_dispatch(mutation):
    catalog, producer = copy.deepcopy(CATALOG), copy.deepcopy(PRODUCER)
    row = next(r for r in catalog['requirements'] if r['client_lane'] in producer['client_lanes'])
    if mutation == 'duplicate':
        catalog['requirements'].append(copy.deepcopy(row))
    elif mutation == 'missing':
        catalog['requirements'].remove(row)
    elif mutation == 'wrong-workflow':
        producer['workflow'] = 'unreviewed.yml'
    elif mutation == 'unknown-tier':
        row['required_tier'] = 'optional'
    else:
        row['contract_revision'] = 'x' * 60001
    with pytest.raises(ValueError):
        context(catalog, producer, CANDIDATE, PIN)


@pytest.mark.parametrize('revision', ['', 'with space', '../leading', 'é', 'x' * 201])
def test_revision_grammar_matches_producer_admission(revision):
    catalog = copy.deepcopy(CATALOG)
    catalog['revision'] = revision
    with pytest.raises(ValueError, match='catalog revision'):
        context(catalog, PRODUCER, CANDIDATE, PIN)


def test_sdk_context_does_not_invent_test_ids_or_include_other_lanes():
    catalog = copy.deepcopy(CATALOG)
    rows = [r for r in catalog['requirements'] if r['client_lane'] == 'sdk-js-certification']
    producer = {'producer': 'honua-sdk-js', 'repository': 'honua-io/honua-sdk-js', 'workflow': 'integration.yml',
                'client_lanes': ['sdk-js-certification'], 'cells': len(rows)}
    pin = catalog['source_revisions']['sdk-js']['commit']
    value = json.loads(context(catalog, producer, CANDIDATE, pin))
    assert len(value['requirements']) == len(rows)
    for original, actual in zip(rows, value['requirements']):
        assert ('test_ids' in actual) == ('test_ids' in original)
        assert actual['client_lane'] == 'sdk-js-certification'


def test_cite_fixture_mapping_is_closed_and_preserves_unrelated_catalog_fields(tmp_path):
    import runpy
    import shutil
    root = tmp_path / 'repo'
    shutil.copytree(ROOT / 'certification', root / 'certification')
    shutil.copy(ROOT / 'platform-manifest.yaml', root)
    namespace = runpy.run_path(str(root / 'certification/generate-protocol-requirements.py'), run_name='fixture_controls')
    expected = {
        'OGC API Features 1.0': 'docker/cite/ogc-api-features/seed.sql',
        'OGC API Tiles 1.0': 'docker/cite/ogc-api-tiles/seed.sql',
        'WFS 1.0': 'docker/cite/shared/test-data', 'WFS 1.1': 'docker/cite/shared/test-data',
        'WFS 2.0': 'docker/cite/shared/test-data', 'WCS 2.0': 'docker/cite/wcs20/seed.sql',
        'WMS 1.3': 'docker/cite/shared/seed/mapserver.sql', 'WMTS 1.0': 'docker/cite/shared/seed/mapserver.sql',
        'WPS 2.0': 'docker/cite/wps20/crs84-echo.xml',
    }
    assert namespace['CITE_FIXTURES'] == expected
    # Execute the actual generator. Each mapped CITE suite changes fixture identity,
    # including the pinned candidate's WPS 2.0 row.
    import subprocess
    import sys
    result = subprocess.run([sys.executable, str(root / 'certification/generate-protocol-requirements.py')], cwd=root, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    actual = json.loads((root / 'certification/protocol-certification-requirements.v1.json').read_text())
    # Reconstruct the old generic CNG fixture binding in a controlled baseline,
    # so the regression remains meaningful after canonical regeneration.
    prior = copy.deepcopy(CATALOG['requirements'])
    for row in prior:
        if row['canonical_client'] == 'OGC CITE' and row['client_version'] in expected:
            row['fixture_revision'] = 'docker/cng/seed.sql@{source_sha}'
    changed = []
    assert len(actual['requirements']) == len(prior)
    for before, after in zip(prior, actual['requirements']):
        if before != after:
            assert before['canonical_client'] == 'OGC CITE'
            assert before['client_version'] in expected
            assert after['fixture_revision'] == expected[before['client_version']] + '@{source_sha}'
            assert {k: v for k, v in after.items() if k != 'fixture_revision'} == {k: v for k, v in before.items() if k != 'fixture_revision'}
            changed.append(before['client_version'])
    matrix = json.loads((ROOT / 'certification/sources/server/capability-matrix.v1.json').read_text())
    implemented_suites = set()
    withheld_suites = set()
    for capability in matrix['capabilities']:
        promoted = bool(capability.get('maturity', {}).get('implemented'))
        for cite in capability.get('cite', []):
            suite = cite['suite']
            if suite not in expected:
                continue
            (implemented_suites if promoted else withheld_suites).add(suite)
    # The closed map still names every suite. A suite whose capability the pinned
    # matrix has not implemented is not a catalog row; an implemented suite must move.
    assert set(changed) == implemented_suites
    assert withheld_suites - implemented_suites == {'WMTS 1.0'}
