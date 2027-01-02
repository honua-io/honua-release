"""Every suite says which server it tested and when, or the result proves nothing."""
import json

import pytest

import other_conformance_suites as ocs
from test_other_conformance_suites import OBSERVED_AT, OTHER_DIGEST, RUN_URL, all_jobs_success, make_candidate_lock, populate_passing_suites


def _case_after(tmp_path, suite, change) -> dict:
    lock = make_candidate_lock()
    populate_passing_suites(tmp_path, lock)
    path = tmp_path / suite / 'suite-provenance.json'
    path.write_text(json.dumps(json.loads(path.read_text(encoding='utf-8')) | change), encoding='utf-8')
    [case] = ocs.normalize_suite_results(lock, RUN_URL, ocs.NormalizeInputs(tmp_path, all_jobs_success()))['cases']
    return case


def test_the_result_is_as_old_as_the_first_suite(tmp_path):
    case = _case_after(tmp_path, 'geotiff', {'observedAt': '2026-12-09T08:00:00Z'})
    assert (case['status'], case['observedAt']) == (ocs.PASSED, '2026-12-09T08:00:00Z')


@pytest.mark.parametrize('suite', ocs.SUITE_IDS)
@pytest.mark.parametrize('change', [
    {'observedAt': None}, {'observedAt': '2026-12-10 10:30'}, {'observedAt': '2999-01-01T00:00:00Z'},
    {'imageDigest': OTHER_DIGEST}, {'suite': 'another'}], ids=str)
def test_a_suite_without_a_time_or_with_another_server_fails(tmp_path, suite, change):
    case = _case_after(tmp_path, suite, change)
    assert case['status'] == ocs.FAILED and f'{suite}: missing or mismatched suite-provenance.json' in case['detail']
    assert 'observedAt' not in case and 'tested' not in case


def test_a_time_to_come_cannot_be_recorded():
    pin = ocs.extract_candidate_pin(make_candidate_lock())
    observed = ocs.ObservedImage(pin.image_ref, pin.image_digest, pin.source_sha, '2999-01-01T00:00:00Z')
    with pytest.raises(ValueError, match='not a past time'):
        ocs.write_suite_provenance(pin, 'edr', observed)
    assert ocs.write_suite_provenance(pin, 'edr', ocs.ObservedImage(
        pin.image_ref, pin.image_digest, pin.source_sha, OBSERVED_AT))['observedAt'] == OBSERVED_AT
