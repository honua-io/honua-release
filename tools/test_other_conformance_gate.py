"""The release gate reads the other conformance suites only as one complete, candidate-bound result."""
from candidate_lock_file import sha256
import other_conformance_suites as ocs
import release_gates as gates
from test_other_conformance_suites import all_jobs_success, make_candidate_lock, populate_passing_suites
from test_release_gates import DRIVER, PLAN, RUN_URL, SERVER, gate, run  # noqa: F401
import workflow_artifacts as artifacts


def test_other_conformance_suites_workflow_wiring_and_planned_status():
    producer = PLAN['producers']['other-conformance-suites']
    assert producer['state'] == gates.PLANNED and producer['evidence'] == 'case-results' and producer['liveAws'] is False
    assert 'cloud-raster.get-tile.tiff' in producer['missing']
    assert 'other-conformance-suites' not in artifacts.load(DRIVER)['jobs']

    wf_path = artifacts.WORKFLOWS / 'other-conformance-suites.yml'
    raw = wf_path.read_text(encoding='utf-8')
    assert "github.event_name == 'workflow_call'" not in raw
    assert 'github.event_name == "workflow_call"' not in raw

    wf = artifacts.load(wf_path)
    assert {'workflow_call', 'workflow_dispatch'} <= set(artifacts.triggers(wf))
    jobs = wf['jobs']
    assert set(ocs.SUITE_IDS) <= jobs.keys()

    prepare = jobs['prepare']
    assert prepare['if'] == "github.repository == 'honua-io/honua-release' && github.ref == 'refs/heads/trunk'"
    checkout = next(step for step in prepare['steps'] if str(step.get('uses', '')).startswith('actions/checkout@'))
    assert checkout['with']['fetch-depth'] == 0
    download = next(step for step in prepare['steps'] if str(step.get('uses', '')).startswith('actions/download-artifact@'))
    assert download['if'] == "inputs.candidate_lock == ''" and download['with']['name'] == 'candidate-lock'
    verify = next(step for step in prepare['steps'] if 'candidate_lock_file.py verify' in step.get('run', ''))
    assert 'if' not in verify and 'mv candidate-lock/candidate-lock.json "$SUPPLIED"' in verify['run']
    upload = next(step for step in prepare['steps'] if str(step.get('uses', '')).startswith('actions/upload-artifact@'))
    assert upload['if'] == "inputs.candidate_lock != ''" and upload['with']['name'] == 'candidate-lock'

    for suite_id in ocs.SUITE_IDS:
        [pull] = [step for step in jobs[suite_id]['steps'] if step.get('uses') == './.github/actions/pull-locked-server-image']
        assert pull['with']['provenance_suite'] == suite_id

    normalize = jobs['normalize']
    assert normalize['if'] == 'always()' and set(normalize['needs']) == {'prepare', *ocs.SUITE_IDS}
    uploads = [step['with'] for step in normalize['steps']
               if str(step.get('uses', '')).startswith('actions/upload-artifact@')]
    assert any(item['name'] == 'other-conformance-suites' and item['path'] == 'case-results.json' for item in uploads)


def test_other_conformance_fails_when_any_suite_fails_or_is_missing(run, tmp_path):
    lock_bytes = make_candidate_lock(digest=SERVER['serverDigest'])
    suites_dir = tmp_path / 'suites'
    populate_passing_suites(suites_dir, lock_bytes)
    passing = ocs.normalize_suite_results(lock_bytes, RUN_URL, ocs.NormalizeInputs(suites_dir, all_jobs_success()))
    assert passing['candidateLockSha256'] == sha256(lock_bytes) and passing['cases'][0]['status'] == ocs.PASSED

    run.lock = lock_bytes
    for name, producer in run.plan['producers'].items():
        if producer['evidence'] == 'case-results':
            run.edit(name, 'case-results.json', lambda doc: doc.update(candidateLockSha256=sha256(lock_bytes)))
    run.write('other-conformance-suites', 'case-results.json', passing)
    assert gate(run.verdict(), 'serves')['status'] == gates.PROVEN

    (suites_dir / 'ogc-api-maps/validator-status.tsv').write_text('maps\t1\n', encoding='utf-8')
    failed = ocs.normalize_suite_results(lock_bytes, RUN_URL, ocs.NormalizeInputs(suites_dir, all_jobs_success()))
    assert failed['cases'][0]['status'] == ocs.FAILED
    run.write('other-conformance-suites', 'case-results.json', failed)
    assert gate(run.verdict(), 'serves')['status'] == gates.RED

    for child in (suites_dir / 'edr').iterdir():
        child.unlink()
    (suites_dir / 'edr').rmdir()
    missing = ocs.normalize_suite_results(lock_bytes, RUN_URL, ocs.NormalizeInputs(suites_dir, all_jobs_success()))
    assert missing['cases'][0]['status'] == ocs.FAILED and 'edr' in missing['cases'][0]['detail']
    run.write('other-conformance-suites', 'case-results.json', missing)
    assert gate(run.verdict(), 'serves')['status'] == gates.RED
