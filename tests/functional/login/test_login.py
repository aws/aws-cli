# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import base64
import json
import os
import webbrowser
from argparse import Namespace
from unittest import mock

import pytest

from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.login.login import LoginCommand

DEFAULT_ARGS = Namespace(remote=False, redirect_port=None)
DEFAULT_GLOBAL_ARGS = Namespace(
    region='us-east-1', endpoint_url=None, verify_ssl=None
)
SAMPLE_ID_TOKEN = (
    'eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzM4NCJ9.eyJpc3MiOiJodHRwczovL3NpZ25pbi5hd'
    '3MuYW1hem9uLmNvbS9zaWduaW4iLCJpYXQiOjE3NjAxMTU3NjQsImV4cCI6MTc2MDExNjk'
    '2NSwiYXVkIjoiYXJuOmF3czpzaWduaW46OjpjbGkvc2FtZS1kZXZpY2UiLCJzdWIiOiJhc'
    'm46YXdzOmlhbTo6MDEyMzQ1Njc4OTAxMjp1c2VyL0FkbWluIiwic2Vzc2lvbl9hcm4iOiJ'
    'hcm46YXdzOmlhbTo6MDEyMzQ1Njc4OTAxMjp1c2VyL0FkbWluIn0.HcleGdakodn9ZbCsR'
    'nsF_F2n5TmQD-OW9zc9oMU7DtNrXQwxzg4jO40N2BMgiTyW'
)


@pytest.fixture(autouse=True)
def mock_auth_code_fetcher():
    # Same-device login creates a local callback server, and binding it does
    # a reverse DNS lookup that can stall for seconds. These tests mock
    # fetch_token, so the server is never used.
    with mock.patch(
        'awscli.customizations.login.login.AuthCodeFetcher', autospec=True
    ) as auth_code_fetcher:
        yield auth_code_fetcher


@pytest.fixture(autouse=True)
def mock_stdin_a_tty():
    # The prompts below only run on a terminal, which tests don't have
    with mock.patch(
        'awscli.customizations.login.login.is_stdin_a_tty', return_value=True
    ) as is_a_tty:
        yield is_a_tty


@pytest.fixture(autouse=True)
def mock_region_prompt():
    # Accept the default at the region prompt, as pressing Enter would
    with mock.patch(
        'awscli.customizations.configure.sso.PTKPrompt.get_value',
        side_effect=lambda default, *args, **kwargs: default,
    ) as get_value:
        yield get_value


@pytest.fixture
def mock_token_loader():
    return mock.Mock()


@pytest.fixture
def mock_config_file_writer():
    return mock.Mock()


@pytest.fixture
def mock_session():
    def config_variables(key):
        if key == 'config_file':
            return 'configfile'
        return None

    mock_session = mock.Mock()
    mock_session.profile = 'profile-name'
    mock_session.available_profiles = ['profile-name']
    mock_session.get_config_variable.side_effect = config_variables
    mock_session.full_config = {'profiles': {'profile-name': {}}}
    mock_session.get_scoped_config.return_value = {}
    mock_session._profile_map = {'profile-name': {}}
    mock_session.user_agent_extra = ''
    mock_session.emit_first_non_none_response.return_value = None

    return mock_session


@pytest.fixture
def mock_login_command(
    mock_session, mock_token_loader, mock_config_file_writer
):
    return LoginCommand(
        mock_session,
        mock_token_loader,
        mock_config_file_writer,
    )


@pytest.mark.parametrize('redirect_port', [None, 34535])
@mock.patch('awscli.customizations.login.login.AuthCodeFetcher')
@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
def test_run_main_same_device_flow(
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_auth_code_fetcher,
    mock_login_command,
    mock_token_loader,
    mock_config_file_writer,
    redirect_port,
):
    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )

    args = []
    if redirect_port is not None:
        args = ['--redirect-port', str(redirect_port)]
    mock_login_command(args, DEFAULT_GLOBAL_ARGS)

    mock_token_fetcher.assert_called_once()
    mock_auth_code_fetcher.assert_called_once_with(redirect_port=redirect_port)

    mock_token_loader.save_token.assert_called_once_with(
        'arn:aws:iam::0123456789012:user/Admin',
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
            'signInRegion': 'us-east-1',
        },
    )

    mock_config_file_writer.update_config.assert_called_once_with(
        {
            '__section__': "profile profile-name",
            'login_session': 'arn:aws:iam::0123456789012:user/Admin',
            'region': 'us-east-1',
        },
        'configfile',
    )


@pytest.mark.parametrize('redirect_port', [-1, 0, 65536])
def test_invalid_redirect_port(mock_login_command, redirect_port):
    with mock.patch.object(mock_login_command, '_resolve_region') as region:
        with pytest.raises(ParamValidationError, match='--redirect-port'):
            mock_login_command(
                ['--redirect-port', str(redirect_port)], DEFAULT_GLOBAL_ARGS
            )
    region.assert_not_called()
    mock_login_command._session.create_client.assert_not_called()


@pytest.mark.parametrize('redirect_port', [None, 34535])
@mock.patch('awscli.customizations.login.login.AuthCodeFetcher')
@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.CrossDeviceLoginTokenFetcher.fetch_token'
)
def test_run_main_cross_device_flow(
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_auth_code_fetcher,
    mock_login_command,
    mock_token_loader,
    mock_config_file_writer,
    redirect_port,
):
    args = ['--remote']
    if redirect_port is not None:
        args += ['--redirect-port', str(redirect_port)]

    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )

    mock_login_command(args, DEFAULT_GLOBAL_ARGS)

    mock_token_fetcher.assert_called_once()
    mock_auth_code_fetcher.assert_not_called()

    mock_token_loader.save_token.assert_called_once_with(
        'arn:aws:iam::0123456789012:user/Admin',
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
            'signInRegion': 'us-east-1',
        },
    )

    mock_config_file_writer.update_config.assert_called_once_with(
        {
            '__section__': "profile profile-name",
            'login_session': 'arn:aws:iam::0123456789012:user/Admin',
            'region': 'us-east-1',
        },
        'configfile',
    )


@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
def test_no_verify_ssl_on_signin_client(
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_login_command,
    mock_token_loader,
    mock_config_file_writer,
):
    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )

    # Simulate setting --no-verify-ssl
    global_args = Namespace(**vars(DEFAULT_GLOBAL_ARGS))
    global_args.verify_ssl = False

    mock_login_command._run_main(DEFAULT_ARGS, global_args)

    # Assert that verify was set correctly on the custom signin client
    mock_login_command._session.create_client.assert_called_once_with(
        'signin',
        config=mock.ANY,
        endpoint_url=mock.ANY,
        verify=False,
    )


@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
@mock.patch('awscli.customizations.configure.sso.PTKPrompt.get_value')
def test_new_profile_without_region(
    mock_prompt,
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_login_command,
    mock_token_loader,
    mock_config_file_writer,
    mock_session,
):
    # Use a different profile than mocked above,
    # simulating a new one via --profile
    mock_session.profile = 'new-profile'
    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )

    # Don't set a region via args, rather prompt the user for one
    global_args = Namespace(region=None, endpoint_url=None, verify_ssl=None)
    mock_prompt.return_value = 'us-west-2'

    mock_login_command._run_main(DEFAULT_ARGS, global_args)

    mock_prompt.assert_called_once()
    mock_token_fetcher.assert_called_once()

    # The prompted region is the one we signed in to, so it's the one
    # recorded for the refresh.
    saved_token = mock_token_loader.save_token.call_args[0][1]
    assert saved_token['signInRegion'] == 'us-west-2'

    mock_config_file_writer.update_config.assert_called_once_with(
        {
            '__section__': "profile new-profile",
            'login_session': 'arn:aws:iam::0123456789012:user/Admin',
            'region': 'us-west-2',
        },
        'configfile',
    )


@pytest.mark.parametrize(
    'profile_config,expected_to_abort',
    [
        pytest.param({}, False, id="Empty profile"),
        pytest.param(
            {'login_session': 'arn:aws:iam::0123456789012:user/Admin'},
            False,
            id="Existing login profile",
        ),
        pytest.param(
            {'web_identity_token_file': '/path'},
            True,
            id="Web Identity Token profile",
        ),
        pytest.param({'sso_role_name': 'role'}, True, id="SSO profile"),
        pytest.param(
            {'aws_access_key_id': 'AKIAIOSFODNN7EXAMPLE'},
            True,
            id="IAM access key profile",
        ),
        pytest.param(
            {'role_arn': 'arn:aws:iam::123456789012:role/MyRole'},
            True,
            id="Assume role profile",
        ),
        pytest.param(
            {'credential_process': '/path/to/credential/process'},
            True,
            id="Credential process profile",
        ),
    ],
)
@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
def test_abort_if_profile_has_existing_credentials(
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_login_command,
    mock_session,
    mock_token_loader,
    profile_config,
    expected_to_abort,
):
    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )
    mock_session.full_config = {'profiles': {'profile-name': profile_config}}

    if expected_to_abort:
        with pytest.raises(ConfigurationError):
            mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)
            mock_token_fetcher.assert_not_called()
    else:
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)
        mock_token_fetcher.assert_called_once()


@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
@mock.patch('awscli.customizations.login.login.maybe_prompt_agent_toolkit')
def test_prompts_agent_toolkit_for_new_profile(
    mock_prompt,
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_login_command,
    mock_session,
):
    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )
    # Profile does not exist yet — this is a new-profile setup.
    mock_session.available_profiles = []
    mock_session.full_config = {'profiles': {}}

    mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)
    mock_prompt.assert_called_once_with(
        mock_session, DEFAULT_GLOBAL_ARGS, region='us-east-1'
    )


@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
@mock.patch('awscli.customizations.login.login.maybe_prompt_agent_toolkit')
def test_no_agent_toolkit_prompt_for_existing_profile(
    mock_prompt,
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_login_command,
    mock_session,
):
    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )
    # Profile already exists — this is re-auth, not setup.
    mock_session.available_profiles = ['profile-name']
    mock_session.full_config = {'profiles': {'profile-name': {}}}

    mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)
    mock_prompt.assert_not_called()


@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
def test_no_sign_in_region_with_endpoint_override(
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_login_command,
    mock_token_loader,
):
    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )

    # An endpoint override supplies the host, so the resolved region no
    # longer describes where the login went and isn't recorded.
    global_args = Namespace(**vars(DEFAULT_GLOBAL_ARGS))
    global_args.endpoint_url = 'https://signin.example.com'

    mock_login_command._run_main(DEFAULT_ARGS, global_args)

    saved_token = mock_token_loader.save_token.call_args[0][1]
    assert 'signInRegion' not in saved_token


@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
def test_no_sign_in_region_with_configured_endpoint(
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_login_command,
    mock_token_loader,
    mock_session,
):
    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )

    # An endpoint set in the environment or config file redirects Sign-In
    # just as --endpoint-url does, so the region isn't recorded either.
    with mock.patch.dict(
        os.environ, {'AWS_ENDPOINT_URL_SIGNIN': 'https://signin.example.com'}
    ):
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    saved_token = mock_token_loader.save_token.call_args[0][1]
    assert 'signInRegion' not in saved_token


@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
def test_sign_in_region_when_configured_endpoints_ignored(
    mock_token_fetcher,
    mock_base_sign_in_uri,
    mock_login_command,
    mock_token_loader,
    mock_session,
):
    mock_base_sign_in_uri.return_value = 'https://foo'
    mock_token_fetcher.return_value = (
        {
            'accessToken': 'access_token',
            'idToken': SAMPLE_ID_TOKEN,
            'expiresIn': 3600,
        },
        'arn:aws:iam::0123456789012:user/Admin',
    )
    mock_session.get_config_variable.side_effect = lambda key: {
        'config_file': 'configfile',
        'ignore_configured_endpoint_urls': True,
    }.get(key)

    with mock.patch.dict(
        os.environ, {'AWS_ENDPOINT_URL_SIGNIN': 'https://signin.example.com'}
    ):
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    saved_token = mock_token_loader.save_token.call_args[0][1]
    assert saved_token['signInRegion'] == 'us-east-1'


def _id_token(**claims):
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {'sub': 'arn:aws:iam::0123456789012:user/Admin', **claims}
        ).encode()
    ).decode()
    return f'header.{payload.rstrip("=")}.signature'


@pytest.fixture
def mock_fetch_token():
    with mock.patch(
        'awscli.customizations.login.utils.get_base_sign_in_uri',
        return_value='https://foo',
    ):
        with mock.patch(
            'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher'
            '.fetch_token'
        ) as fetch_token:
            fetch_token.return_value = _login_token()
            yield fetch_token


def _login_token(**claims):
    return (
        {'accessToken': 'access_token', 'idToken': _id_token(**claims)},
        'arn:aws:iam::0123456789012:user/Admin',
    )


def _expected_profile(region=None):
    expected = {
        '__section__': 'profile profile-name',
        'login_session': 'arn:aws:iam::0123456789012:user/Admin',
    }
    if region:
        expected['region'] = region
    return expected


def test_prompts_for_profile_region_after_region_arg(
    mock_login_command,
    mock_fetch_token,
    mock_token_loader,
    mock_config_file_writer,
    mock_region_prompt,
):
    mock_region_prompt.side_effect = None
    mock_region_prompt.return_value = 'eu-west-1'

    mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    # The prompt offers the region we signed in with, but the answer is
    # only the profile's default and doesn't change where refresh goes.
    assert mock_region_prompt.call_count == 1
    assert mock_region_prompt.call_args[0][0] == 'us-east-1'
    saved_token = mock_token_loader.save_token.call_args[0][1]
    assert saved_token['signInRegion'] == 'us-east-1'
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile('eu-west-1'), 'configfile'
    )


def test_prompts_for_profile_region_after_environment_region(
    mock_login_command,
    mock_session,
    mock_fetch_token,
    mock_config_file_writer,
    mock_region_prompt,
):
    mock_session.get_config_variable.side_effect = {
        'config_file': 'configfile',
        'region': 'us-west-2',
    }.get
    global_args = Namespace(region=None, endpoint_url=None, verify_ssl=None)

    mock_login_command._run_main(DEFAULT_ARGS, global_args)

    assert mock_region_prompt.call_count == 1
    assert mock_region_prompt.call_args[0][0] == 'us-west-2'
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile('us-west-2'), 'configfile'
    )


def test_profile_region_prompt_defaults_to_home_region(
    mock_login_command,
    mock_fetch_token,
    mock_config_file_writer,
    mock_region_prompt,
):
    mock_fetch_token.return_value = _login_token(aws_home_region='us-east-2')

    with mock.patch(
        'awscli.customizations.login.login.yes_no_choice'
    ) as choice:
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    # The prompt already offered the home region, so there's no question
    assert mock_region_prompt.call_args[0][0] == 'us-east-2'
    assert choice.call_count == 0
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile('us-east-2'), 'configfile'
    )


@pytest.mark.parametrize(
    'accepts,expected_region',
    [(True, 'us-east-2'), (False, 'us-east-1')],
    ids=['accepted', 'declined'],
)
def test_asks_to_use_home_region_after_initial_prompt(
    mock_login_command,
    mock_session,
    mock_fetch_token,
    mock_config_file_writer,
    mock_region_prompt,
    accepts,
    expected_region,
):
    mock_session.profile = 'new-profile'
    mock_fetch_token.return_value = _login_token(aws_home_region='us-east-2')
    global_args = Namespace(region=None, endpoint_url=None, verify_ssl=None)

    with mock.patch(
        'awscli.customizations.login.login.yes_no_choice',
        return_value=accepts,
    ) as choice:
        mock_login_command._run_main(DEFAULT_ARGS, global_args)

    assert mock_region_prompt.call_count == 1
    assert choice.call_count == 1
    mock_config_file_writer.update_config.assert_called_once_with(
        {
            '__section__': 'profile new-profile',
            'login_session': 'arn:aws:iam::0123456789012:user/Admin',
            'region': expected_region,
        },
        'configfile',
    )


@pytest.mark.parametrize(
    'accepts,expected_region',
    [(True, 'us-east-2'), (False, None)],
    ids=['accepted', 'declined'],
)
def test_asks_before_overriding_profile_region_with_home_region(
    mock_login_command,
    mock_session,
    mock_fetch_token,
    mock_config_file_writer,
    mock_region_prompt,
    accepts,
    expected_region,
):
    mock_session.full_config = {
        'profiles': {'profile-name': {'region': 'us-east-1'}}
    }
    mock_fetch_token.return_value = _login_token(aws_home_region='us-east-2')

    with mock.patch(
        'awscli.customizations.login.login.yes_no_choice',
        return_value=accepts,
    ) as choice:
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    assert mock_region_prompt.call_count == 0
    assert choice.call_count == 1
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile(expected_region), 'configfile'
    )


@pytest.mark.parametrize(
    'claims', [{}, {'aws_home_region': ''}, {'aws_home_region': 'us-west-2'}]
)
def test_no_home_region_question_when_missing_or_matching(
    mock_login_command,
    mock_session,
    mock_fetch_token,
    mock_config_file_writer,
    mock_region_prompt,
    claims,
):
    mock_session.full_config = {
        'profiles': {'profile-name': {'region': 'us-west-2'}}
    }
    mock_fetch_token.return_value = _login_token(**claims)

    with mock.patch(
        'awscli.customizations.login.login.yes_no_choice'
    ) as choice:
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    assert mock_region_prompt.call_count == 0
    assert choice.call_count == 0
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile(), 'configfile'
    )


def test_no_region_prompt_without_a_terminal(
    mock_login_command,
    mock_fetch_token,
    mock_token_loader,
    mock_config_file_writer,
    mock_region_prompt,
    mock_stdin_a_tty,
):
    # Passing --region is how a login runs without a terminal, so there is
    # nobody to answer a prompt and no region is saved.
    mock_stdin_a_tty.return_value = False

    mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    mock_region_prompt.assert_not_called()
    mock_token_loader.save_token.assert_called_once()
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile(), 'configfile'
    )


def test_no_home_region_question_without_a_terminal(
    mock_login_command,
    mock_session,
    mock_fetch_token,
    mock_config_file_writer,
    mock_stdin_a_tty,
):
    mock_stdin_a_tty.return_value = False
    mock_session.full_config = {
        'profiles': {'profile-name': {'region': 'us-east-1'}}
    }
    mock_fetch_token.return_value = _login_token(aws_home_region='us-east-2')

    with mock.patch(
        'awscli.customizations.login.login.yes_no_choice'
    ) as choice:
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    choice.assert_not_called()
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile(), 'configfile'
    )


@pytest.mark.parametrize('error', [KeyboardInterrupt, EOFError])
def test_login_completes_when_region_prompt_is_declined(
    mock_login_command,
    mock_fetch_token,
    mock_token_loader,
    mock_config_file_writer,
    mock_region_prompt,
    error,
):
    # The sign-in cannot be undone by the time we prompt, so declining the
    # region leaves the login intact and only omits the region.
    mock_region_prompt.side_effect = error

    mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    mock_token_loader.save_token.assert_called_once()
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile(), 'configfile'
    )


@pytest.mark.parametrize(
    'profile_config,expected_style',
    [
        pytest.param(
            {'web_identity_token_file': '/path'},
            'Web Identity',
            id='web identity',
        ),
        pytest.param({'sso_role_name': 'role'}, 'SSO', id='sso role'),
        pytest.param(
            {'sso_account_id': '123456789012'}, 'SSO', id='sso account'
        ),
        pytest.param(
            {'aws_access_key_id': 'AKIAIOSFODNN7EXAMPLE'},
            'Access Key',
            id='access key',
        ),
        pytest.param(
            {'role_arn': 'arn:aws:iam::123456789012:role/MyRole'},
            'Assume Role',
            id='assume role',
        ),
        pytest.param(
            {'credential_process': '/path/to/credential/process'},
            'Credential Process',
            id='credential process',
        ),
        pytest.param(
            {
                'web_identity_token_file': '/path',
                'sso_role_name': 'role',
                'aws_access_key_id': 'AKIAIOSFODNN7EXAMPLE',
            },
            'Web Identity',
            id='web identity before sso and keys',
        ),
        pytest.param(
            {
                'sso_role_name': 'role',
                'aws_access_key_id': 'AKIAIOSFODNN7EXAMPLE',
            },
            'SSO',
            id='sso before keys',
        ),
        pytest.param(
            {
                'aws_access_key_id': 'AKIAIOSFODNN7EXAMPLE',
                'role_arn': 'arn:aws:iam::123456789012:role/MyRole',
                'credential_process': '/path/to/credential/process',
            },
            'Access Key',
            id='keys before role and process',
        ),
    ],
)
def test_existing_credentials_error_names_the_style(
    mock_login_command,
    mock_session,
    mock_fetch_token,
    mock_token_loader,
    mock_config_file_writer,
    profile_config,
    expected_style,
):
    mock_session.full_config = {'profiles': {'profile-name': profile_config}}

    with pytest.raises(ConfigurationError) as error:
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    assert str(error.value) == (
        "Profile 'profile-name' is already configured with "
        f"{expected_style} credentials.\n\n"
        "You may run 'aws login --profile new-profile-name' to create a new "
        "profile with the specified name. Otherwise you must first manually "
        "remove the existing credentials from 'profile-name'.\n"
    )
    mock_fetch_token.assert_not_called()
    mock_token_loader.save_token.assert_not_called()
    mock_config_file_writer.update_config.assert_not_called()


def test_declining_new_session_for_existing_profile_saves_nothing(
    mock_login_command,
    mock_session,
    mock_fetch_token,
    mock_token_loader,
    mock_config_file_writer,
):
    mock_session.full_config = {
        'profiles': {
            'profile-name': {
                'region': 'us-east-1',
                'login_session': 'arn:aws:iam::0123456789012:user/Other',
            }
        }
    }

    with mock.patch(
        'awscli.customizations.login.login.yes_no_choice',
        return_value=False,
    ) as choice:
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    choice.assert_called_once_with(
        '\nProfile profile-name is already configured to use session '
        'arn:aws:iam::0123456789012:user/Other. Do you want to overwrite it '
        'to use arn:aws:iam::0123456789012:user/Admin instead? (y/n): '
    )
    mock_token_loader.save_token.assert_not_called()
    mock_config_file_writer.update_config.assert_not_called()


def test_accepting_new_session_for_existing_profile_updates_it(
    mock_login_command,
    mock_session,
    mock_fetch_token,
    mock_token_loader,
    mock_config_file_writer,
):
    mock_session.full_config = {
        'profiles': {
            'profile-name': {
                'region': 'us-east-1',
                'login_session': 'arn:aws:iam::0123456789012:user/Other',
            }
        }
    }

    with mock.patch(
        'awscli.customizations.login.login.yes_no_choice',
        return_value=True,
    ) as choice:
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    choice.assert_called_once()
    mock_token_loader.save_token.assert_called_once()
    assert (
        mock_token_loader.save_token.call_args[0][0]
        == 'arn:aws:iam::0123456789012:user/Admin'
    )
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile(), 'configfile'
    )


def test_same_session_for_existing_profile_does_not_ask(
    mock_login_command,
    mock_session,
    mock_fetch_token,
    mock_token_loader,
    mock_config_file_writer,
):
    mock_session.full_config = {
        'profiles': {
            'profile-name': {
                'region': 'us-east-1',
                'login_session': 'arn:aws:iam::0123456789012:user/Admin',
            }
        }
    }

    with mock.patch(
        'awscli.customizations.login.login.yes_no_choice'
    ) as choice:
        mock_login_command._run_main(DEFAULT_ARGS, DEFAULT_GLOBAL_ARGS)

    choice.assert_not_called()
    mock_token_loader.save_token.assert_called_once()
    mock_config_file_writer.update_config.assert_called_once_with(
        _expected_profile(), 'configfile'
    )
