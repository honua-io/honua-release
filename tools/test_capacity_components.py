"""Synthetic evidence for the capacity component contract."""
import copy

import pytest

import check_capacity_soak as gate
from digests import file_sha256_hex
from test_check_capacity_soak import (
    IMAGE_DIGEST, LOCK, LOCK_PATH, REVISION, _recover_after, _set_drill, receipt,
)


def evaluate(lock, value, root):
    return gate.evaluate(lock, value, file_sha256_hex(LOCK_PATH), REVISION, root, IMAGE_DIGEST)


def test_capacity_evidence_passes_for_worker_and_database(tmp_path):
    assert evaluate(LOCK, receipt(tmp_path), tmp_path) == []
    assert gate.capacity_components(LOCK) == ('worker', 'database')


@pytest.mark.parametrize('components', [[], ['worker'], ['database'], ['worker', 'database', 'other'],
                                        ['worker', 'database', 'database'], ['worker', 'database', 'redis'], None])
def test_unknown_or_incomplete_component_policy_fails(tmp_path, components):
    lock = copy.deepcopy(LOCK)
    lock['capacityComponents'] = components
    assert evaluate(lock, receipt(tmp_path), tmp_path)


@pytest.mark.parametrize('dependency', ['worker', 'database'])
def test_current_contract_requires_every_fault(tmp_path, dependency):
    value = receipt(tmp_path)
    _set_drill(value, tmp_path, lambda drill: drill.update(recoveries=[
        event for event in drill['recoveries'] if event['dependency'] != dependency
    ]))
    assert any(f'{dependency} fault did not recover' in failure
               for failure in evaluate(LOCK, value, tmp_path))


@pytest.mark.parametrize('dependency,seconds', [('worker', 20), ('database', 37)])
def test_current_contract_enforces_recovery_deadlines(tmp_path, dependency, seconds):
    value = receipt(tmp_path)
    _recover_after(value, tmp_path, dependency, seconds)
    assert any(f'fault drill: {dependency} recovered in {seconds}s, beyond' in failure
               for failure in evaluate(LOCK, value, tmp_path))


@pytest.mark.parametrize('mutation', ['database', 'population', 'integrity', 'jobs', 'binding'])
def test_current_contract_keeps_evidence_controls(tmp_path, mutation):
    value = receipt(tmp_path)
    if mutation == 'database':
        del value['topology']['database']
    elif mutation == 'population':
        value['signals']['saturationRatio']['observationPopulation']['sampleCount'] = 183
    elif mutation == 'integrity':
        value['faultDrill']['dataIntegrity']['payloadSha256'] = 'f' * 64
    elif mutation == 'jobs':
        value['faultDrill']['gpJobs']['stuckJobIds'] = ['unfinished']
    else:
        value['lockSha256'] = '0' * 64
    assert evaluate(LOCK, value, tmp_path)
