import json

import pytest

from ai_journey_eval.trial_seal import SEAL, break_seal, require_unchanged, seal_trials


@pytest.fixture
def campaign(tmp_path):
    for name in ('trials/one', 'crashed/two/1'):
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / 'trial.json').write_text('{"readings": [{"weakens": true}]}')
    seal_trials(tmp_path)
    return tmp_path


def test_untouched_records_give_one_digest_and_an_unfinished_campaign_none(campaign):
    assert require_unchanged(campaign).startswith('sha256:')
    assert json.loads((campaign / SEAL).read_text()).keys() == {'trials/one/trial.json', 'crashed/two/1/trial.json'}
    break_seal(campaign)
    assert require_unchanged(campaign) is None


@pytest.mark.parametrize('change', [
    lambda campaign: (campaign / 'trials/one/trial.json').write_text('{"readings": [{"weakens": false}]}'),
    lambda campaign: (campaign / 'crashed/two/1/trial.json').unlink(),
    lambda campaign: (campaign / 'trials/one/more.json').write_text('{}')], ids=['edited', 'removed', 'added'])
def test_a_changed_record_is_refused(campaign, change):
    change(campaign)
    with pytest.raises(SystemExit, match='changed after the trials ended'):
        require_unchanged(campaign)
