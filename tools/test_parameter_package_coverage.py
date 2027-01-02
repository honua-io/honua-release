"""Coverage, catalog, image pin, and fail-closed merge tests for parameter-packages."""
from __future__ import annotations

import dataclasses

from candidate_lock_file import sha256
from launch_stack_aws import DEFAULT_IDENTITY_PROVIDER, EXTERNAL_IDENTITY_PROVIDER
import parameter_packages as pp
from test_parameter_packages import (
    RUN_URL, make_env, make_fake_deps, make_lock_and_template, make_mini_packages,
    make_run_spec, make_template_dict,
)
from test_run_launch_stack_qualification import INDEX_DIGEST


def test_canonical_catalog_includes_default_cognito_and_distinct_packages():
    catalog = pp.load_canonical_packages()
    names = [pkg.name for pkg in catalog]
    assert len(names) == len(set(names)) and len(catalog) >= 4
    cognito = [pkg for pkg in catalog if pkg.name == 'default-cognito']
    assert len(cognito) == 1 and cognito[0].sign_in == DEFAULT_IDENTITY_PROVIDER
    assert cognito[0].use_template_image is True and cognito[0].parameters == {}
    assert {pkg.region for pkg in catalog} == {'us-east-1'}
    assert any(pkg.sign_in == EXTERNAL_IDENTITY_PROVIDER for pkg in catalog)


def test_new_uncovered_template_condition_and_rule_violation_fail_closed(tmp_path):
    tpl = make_template_dict()
    tpl['Parameters']['NewFeature'] = {'Type': 'String', 'Default': 'false', 'AllowedValues': ['true', 'false']}
    tpl['Conditions']['NewFeatureOn'] = {'Fn::Equals': [{'Ref': 'NewFeature'}, 'true']}
    bundle = make_lock_and_template(tpl)
    deps, created = make_fake_deps(bundle[1])
    res = pp.run_parameter_packages(make_run_spec(tmp_path / 'u', bundle), deps, make_mini_packages())
    assert res['cases'][0]['status'] == pp.FAILED and 'NewFeatureOn' in res['cases'][0]['detail'] and created == []

    base_bundle = make_lock_and_template()
    deps2, created2 = make_fake_deps(base_bundle[1])
    bad_rule = (
        pp.ParameterPackage(name='no-admin', region='us-east-1', sign_in=DEFAULT_IDENTITY_PROVIDER,
                            parameters={'AdminEmail': ''}, use_template_image=True),
        make_mini_packages()[1],
    )
    res2 = pp.run_parameter_packages(make_run_spec(tmp_path / 'r', base_bundle), deps2, bad_rule)
    assert res2['cases'][0]['status'] == pp.FAILED and 'CognitoAdmin' in res2['cases'][0]['detail'] and created2 == []


def _preflight_in(tmp_path, regions: tuple[str, str], extra_conditions: dict | None = None) -> dict:
    template = make_template_dict()
    template['Conditions'].update(extra_conditions or {})
    bundle = make_lock_and_template(template)
    deps, _ = make_fake_deps(bundle[1])
    packages = tuple(dataclasses.replace(pkg, region=region) for pkg, region in zip(make_mini_packages(), regions))
    secret = f'arn:aws:secretsmanager:{regions[1]}:123456789012:secret:oidc-AbCdEf'
    env = make_env(HONUA_GATE_PP_EXTERNAL_OIDC_CLIENT_SECRET_ARN=secret)
    return pp.run_preflight(make_run_spec(tmp_path, bundle, env), deps, packages)


def test_preflight_names_the_one_branch_no_package_can_reach(tmp_path):
    one_region = _preflight_in(tmp_path / 'one', ('us-east-1', 'us-east-1'))
    assert one_region['status'] == pp.PASSED
    assert 'not tested: OpsEast=false (no gate installs outside us-east-1' in one_region['detail']

    two_regions = _preflight_in(tmp_path / 'two', ('us-east-1', 'us-west-2'))
    assert two_regions['status'] == pp.PASSED and 'not tested' not in two_regions['detail']


def test_preflight_still_fails_on_any_other_unseen_region_branch(tmp_path):
    new_condition = {'NewRegionOnly': {'Fn::Equals': [{'Ref': 'AWS::Region'}, 'us-east-1']}}
    unlisted = _preflight_in(tmp_path / 'new', ('us-east-1', 'us-east-1'), new_condition)
    assert unlisted['status'] == pp.FAILED
    assert 'NewRegionOnly' in unlisted['detail'] and 'OpsEast' not in unlisted['detail']

    never_east = _preflight_in(tmp_path / 'west', ('us-west-2', 'us-west-2'))
    assert never_east['status'] == pp.FAILED and 'OpsEast' in never_east['detail']


def test_broken_cognito_sign_in_output_fails_closed(tmp_path):
    bundle = make_lock_and_template()

    def drop_cognito(stack_name: str, outputs: list[dict], _params: dict) -> None:
        if stack_name.endswith('-default-cognito'):
            outputs[:] = [o for o in outputs if o['OutputKey'] != 'CognitoHostedUiUrl']

    deps, _ = make_fake_deps(bundle[1], mutate_outputs=drop_cognito)
    result = pp.run_parameter_packages(make_run_spec(tmp_path, bundle), deps, make_mini_packages())
    assert result['cases'][0]['status'] == pp.FAILED and 'CognitoHostedUiUrl' in result['cases'][0]['detail']


def test_server_image_override_pins_standing_ecr_repo_and_rejects_wrong_digest_or_tag(tmp_path):
    bundle = make_lock_and_template()
    pkg = (
        *make_mini_packages()[:1],
        pp.ParameterPackage(
            name='ecr-west', region='us-west-2', sign_in=EXTERNAL_IDENTITY_PROVIDER,
            oidc_env_prefix='HONUA_GATE_PP_EXTERNAL_',
            parameters={'Protection': 'Watch', 'DeletionProtection': 'false', 'ConsoleBundleVersion': 'off',
                        'Size': 'Large', 'MinTasks': '0', 'EnableVaultLock': 'true'},
            env_bindings={'ServerImageUri': 'HONUA_GATE_PP_EXTERNAL_SERVER_IMAGE_URI'},
        ),
    )
    deps, created = make_fake_deps(bundle[1])
    res_missing = pp.run_parameter_packages(make_run_spec(tmp_path / 'm', bundle), deps, pkg)
    assert res_missing['cases'][0]['status'] == pp.FAILED and 'HONUA_GATE_PP_EXTERNAL_SERVER_IMAGE_URI' in res_missing['cases'][0]['detail']

    for bad_val in (f'123456789012.dkr.ecr.us-west-2.amazonaws.com/honua-server@sha256:{"9" * 64}',
                    '123456789012.dkr.ecr.us-west-2.amazonaws.com/honua-server:latest'):
        res_bad = pp.run_parameter_packages(
            make_run_spec(tmp_path / 'b', bundle, make_env(HONUA_GATE_PP_EXTERNAL_SERVER_IMAGE_URI=bad_val)), deps, pkg,
        )
        assert res_bad['cases'][0]['status'] == pp.FAILED and created == []

    ecr_repo = '123456789012.dkr.ecr.us-west-2.amazonaws.com/honua-server'
    res_ok = pp.run_parameter_packages(
        make_run_spec(tmp_path / 'ok', bundle, make_env(HONUA_GATE_PP_EXTERNAL_SERVER_IMAGE_URI=ecr_repo)), deps, pkg,
    )
    assert res_ok['cases'][0]['status'] == pp.PASSED
    west_call = next(item for item in created if item['stack_name'].endswith('-ecr-west'))
    assert west_call['params']['ServerImageUri'] == f'{ecr_repo}@{INDEX_DIGEST}'


def test_merge_package_results_fails_closed_on_missing_failed_or_foreign_results():
    lock_bytes, _ = make_lock_and_template()
    lock_sha = sha256(lock_bytes)
    catalog = make_mini_packages()
    good_pre = {'schema': pp.PREFLIGHT_SCHEMA, 'candidateLockSha256': lock_sha, 'status': pp.PASSED,
                'detail': 'not tested: OpsEast=false', 'requiredConditionCount': 12, 'packages': [p.name for p in catalog]}
    good_pkgs = {
        p.name: {'schema': pp.PACKAGE_RESULT_SCHEMA, 'candidateLockSha256': lock_sha,
                 'package': p.name, 'status': pp.PASSED, 'detail': 'ok', 'evidence': RUN_URL}
        for p in catalog
    }
    ok = pp.merge_package_results(lock_bytes, RUN_URL, pp.MergeInput('success', 'success', good_pre, good_pkgs, catalog))
    assert ok['cases'][0]['status'] == pp.PASSED and 'not tested: OpsEast=false' in ok['cases'][0]['detail']

    cases = [
        pp.MergeInput('failure', 'skipped', {**good_pre, 'status': pp.FAILED, 'detail': 'missing var'}, {}, catalog),
        pp.MergeInput('success', 'success', good_pre, {catalog[0].name: good_pkgs[catalog[0].name]}, catalog),
        pp.MergeInput('success', 'failure', good_pre,
                      {**good_pkgs, catalog[1].name: {**good_pkgs[catalog[1].name], 'status': pp.FAILED, 'detail': 'boom'}}, catalog),
        pp.MergeInput('success', 'success', good_pre,
                      {**good_pkgs, catalog[0].name: {**good_pkgs[catalog[0].name], 'candidateLockSha256': 'sha256:' + '0' * 64}}, catalog),
        pp.MergeInput('success', 'cancelled', good_pre, good_pkgs, catalog),
        pp.MergeInput('success', 'success', good_pre, {**good_pkgs, 'extra': good_pkgs[catalog[0].name]}, catalog),
    ]
    for merge_input in cases:
        verdict = pp.merge_package_results(lock_bytes, RUN_URL, merge_input)
        assert verdict['cases'][0]['status'] == pp.FAILED
