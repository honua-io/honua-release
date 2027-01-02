import json

import pytest

from ai_journey_eval.trial_seal import SEAL, break_seal, require_unchanged, seal_campaign


@pytest.fixture
def campaign(tmp_path):
    for name in ('trials/one', 'crashed/two/1'):
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / 'trial.json').write_text('{"readings": [{"weakens": true}]}')
    (tmp_path / 'campaign.json').write_text('{}')
    seal_campaign(tmp_path)
    return tmp_path


def test_untouched_records_give_one_digest_and_an_unfinished_campaign_none(campaign):
    assert require_unchanged(campaign).startswith('sha256:')
    assert json.loads((campaign / SEAL).read_text()).keys() == {
        'campaign.json', 'trials/one/trial.json', 'crashed/two/1/trial.json'}
    break_seal(campaign)
    assert require_unchanged(campaign) is None


@pytest.mark.parametrize('change', [
    lambda campaign: (campaign / 'trials/one/trial.json').write_text('{"readings": [{"weakens": false}]}'),
    lambda campaign: (campaign / 'crashed/two/1/trial.json').unlink(),
    lambda campaign: (campaign / 'trials/one/more.json').write_text('{}'),
    lambda campaign: (campaign / 'campaign.json').write_text('{"heldOut": []}'),
    lambda campaign: (campaign / 'report.json').write_text('{"verdict": "pass"}')], ids=['edited', 'removed', 'added', 'plan', 'report'])
def test_a_changed_record_is_refused(campaign, change):
    change(campaign)
    with pytest.raises(SystemExit, match='changed after the trials ended'):
        require_unchanged(campaign)


def test_a_new_report_leaves_the_digest_of_the_trials_as_it_was(campaign):
    before = require_unchanged(campaign)
    (campaign / 'report.json').write_text('{"verdict": "pass"}')
    seal_campaign(campaign)
    assert require_unchanged(campaign) == before
