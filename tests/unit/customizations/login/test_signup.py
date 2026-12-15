# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from unittest import mock

import pytest

from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.login.signup import SignupCommand
from tests.unit.customizations.login.helpers import (
    PROMPT_INPUT,
    SESSION_ARN,
    make_access_token,
    saved_token,
)


@pytest.fixture
def run_signup(run_login):
    def run(**kwargs):
        return run_login(command_class=SignupCommand, **kwargs)

    return run


@pytest.fixture
def home_region_token(fetch_token):
    fetch_token.same_device.return_value = (
        make_access_token(home_region='eu-north-1'),
        SESSION_ARN,
    )


def test_signup_signs_in_to_us_east_1_and_sets_home_region(
    run_signup, home_region_token, cache_dir, config_path, no_tty, capsys
):
    run_signup(region=None)

    assert saved_token(cache_dir)['signInRegion'] == 'us-east-1'
    assert config_path.read_text() == (
        f'[profile mine]\nlogin_session = {SESSION_ARN}\n'
        'region = eu-north-1\n'
    )
    out = capsys.readouterr().out
    assert 'Set region to eu-north-1, the home region for this account.' in out
    assert f'Updated profile mine to use {SESSION_ARN} credentials.' in out


def test_signup_asks_for_the_create_prompt_when_authorizing(
    run_signup, home_region_token, fetch_token, no_tty
):
    run_signup(region=None)

    fetcher = fetch_token.same_device.call_args[0][0]
    uri = fetcher._get_authorization_uri(
        client_id='client-id',
        expected_state='state',
        code_challenge='challenge=',
    )
    assert '&prompt=create&' in uri


def test_signup_uses_region_option_to_sign_in(
    run_signup, home_region_token, cache_dir, no_tty
):
    run_signup(region='eu-west-1')

    assert saved_token(cache_dir)['signInRegion'] == 'eu-west-1'


def test_signup_ignores_configured_region_when_signing_in(
    run_signup, fetch_token, write_config, cache_dir, no_tty, monkeypatch
):
    write_config('[profile mine]\nregion = ap-south-1\n')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'sa-east-1')

    run_signup(region=None)

    assert saved_token(cache_dir)['signInRegion'] == 'us-east-1'


def test_signup_points_at_configure_when_home_region_is_unknown(
    run_signup, fetch_token, config_path, no_tty, capsys
):
    run_signup(region=None)

    assert config_path.read_text() == (
        f'[profile mine]\nlogin_session = {SESSION_ARN}\n'
    )
    out = capsys.readouterr().out
    assert 'Could not determine the home region for this account.' in out
    assert 'aws configure set region REGION --profile mine' in out


def test_signup_does_not_mention_region_when_profile_has_one_and_home_unknown(
    run_signup, fetch_token, write_config, config_path, no_tty, capsys
):
    write_config('[profile mine]\nregion = us-west-2\n')

    run_signup(region=None)

    assert config_path.read_text() == (
        f'[profile mine]\nregion = us-west-2\nlogin_session = {SESSION_ARN}\n'
    )
    assert 'home region' not in capsys.readouterr().out


def test_signup_replaces_existing_region_with_home_region_when_confirmed(
    run_signup, home_region_token, write_config, config_path, tty, capsys
):
    write_config('[profile mine]\nregion = us-west-2\n')

    with mock.patch(PROMPT_INPUT, return_value='y'):
        run_signup(region=None)

    assert config_path.read_text() == (
        f'[profile mine]\nregion = eu-north-1\nlogin_session = {SESSION_ARN}\n'
    )
    assert 'Set region to eu-north-1' in capsys.readouterr().out


def test_signup_keeps_existing_region_when_home_region_declined(
    run_signup, home_region_token, write_config, config_path, tty, capsys
):
    write_config('[profile mine]\nregion = us-west-2\n')

    with mock.patch(PROMPT_INPUT, return_value='n'):
        run_signup(region=None)

    assert config_path.read_text() == (
        f'[profile mine]\nregion = us-west-2\nlogin_session = {SESSION_ARN}\n'
    )
    assert 'Set region to' not in capsys.readouterr().out


def test_signup_names_aws_signup_when_profile_has_existing_credentials(
    run_signup, fetch_token, write_config
):
    write_config('[profile mine]\naws_access_key_id = AKIAEXAMPLE\n')

    with pytest.raises(ConfigurationError) as exc_info:
        run_signup()

    assert "aws signup --profile new-profile-name" in str(exc_info.value)
    fetch_token.same_device.assert_not_called()
