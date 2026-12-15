# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from argparse import Namespace
from unittest import mock

import pytest
from botocore.hooks import HierarchicalEmitter
from botocore.utils import JSONFileCache, LoginCredentialsLoader

from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.login import register_login_cmds
from awscli.customizations.login.login import LoginCommand
from awscli.customizations.login.logout import LogoutCommand
from awscli.customizations.login.signup import SignupCommand
from tests.unit.customizations.login.helpers import (
    OTHER_SESSION_ARN,
    PROMPT_INPUT,
    REGION_PROMPT,
    SESSION_ARN,
    make_access_token,
    saved_token,
)


def test_login_saves_token_and_login_session_for_a_new_profile(
    run_login, fetch_token, cache_dir, config_path, no_tty, capsys
):
    run_login(profile='mine', region='us-west-2')

    token = saved_token(cache_dir)
    assert token['signInRegion'] == 'us-west-2'
    assert token['accessToken']['accessKeyId'] == 'ASIATESTACCESSKEY'
    assert token['refreshToken'] == 'refresh'
    assert config_path.read_text() == (
        f'[profile mine]\nlogin_session = {SESSION_ARN}\n'
    )
    out = capsys.readouterr().out
    assert f'Updated profile mine to use {SESSION_ARN} credentials.' in out
    assert 'Use "--profile mine" to use the new credentials' in out


def test_login_writes_default_profile_without_profile_hint(
    run_login, fetch_token, config_path, no_tty, capsys
):
    run_login(profile=None)

    assert config_path.read_text() == (
        f'[default]\nlogin_session = {SESSION_ARN}\n'
    )
    out = capsys.readouterr().out
    assert 'Updated profile default to use' in out
    assert '--profile' not in out


def test_login_remote_uses_cross_device_flow(run_login, fetch_token, no_tty):
    run_login(remote=True)

    fetch_token.cross_device.assert_called_once()
    fetch_token.same_device.assert_not_called()


def test_login_same_device_flow_by_default(run_login, fetch_token, no_tty):
    run_login()

    fetch_token.same_device.assert_called_once()
    fetch_token.cross_device.assert_not_called()


def test_login_rejects_invalid_redirect_port_before_signing_in(
    run_login, fetch_token, cache_dir
):
    with pytest.raises(ParamValidationError, match='--redirect-port'):
        run_login(redirect_port=70000)

    fetch_token.same_device.assert_not_called()
    assert list(cache_dir.iterdir()) == []


def test_login_keeps_other_settings_in_existing_profile(
    run_login, fetch_token, write_config, config_path, no_tty
):
    write_config('[profile mine]\nregion = eu-west-1\noutput = json\n')

    run_login(profile='mine', region='us-west-2')

    assert config_path.read_text() == (
        '[profile mine]\nregion = eu-west-1\noutput = json\n'
        f'login_session = {SESSION_ARN}\n'
    )


@pytest.mark.parametrize(
    'profile_config, style',
    [
        ('web_identity_token_file = /tmp/token', 'Web Identity'),
        ('sso_role_name = Admin', 'SSO'),
        ('sso_account_id = 012345678901', 'SSO'),
        ('aws_access_key_id = AKIAEXAMPLE', 'Access Key'),
        ('role_arn = arn:aws:iam::012345678901:role/Admin', 'Assume Role'),
        ('credential_process = /bin/creds', 'Credential Process'),
    ],
)
def test_login_refuses_profile_with_existing_credentials(
    run_login,
    fetch_token,
    write_config,
    config_path,
    cache_dir,
    profile_config,
    style,
):
    original = f'[profile mine]\n{profile_config}\n'
    write_config(original)

    with pytest.raises(ConfigurationError) as exc_info:
        run_login(profile='mine')

    message = str(exc_info.value)
    assert (
        f"Profile 'mine' is already configured with {style} credentials"
        in message
    )
    assert "aws login --profile new-profile-name" in message
    assert config_path.read_text() == original
    assert list(cache_dir.iterdir()) == []
    fetch_token.same_device.assert_not_called()


def test_login_overwrites_different_session_when_confirmed(
    run_login, fetch_token, write_config, config_path, cache_dir, no_tty
):
    write_config(
        f'[profile mine]\nregion = us-west-2\nlogin_session = {OTHER_SESSION_ARN}\n'
    )

    with mock.patch(PROMPT_INPUT, return_value='y') as prompt:
        run_login(profile='mine')

    assert (
        f'already configured to use session {OTHER_SESSION_ARN}'
        in prompt.call_args[0][0]
    )
    assert f'login_session = {SESSION_ARN}' in config_path.read_text()
    assert OTHER_SESSION_ARN not in config_path.read_text()
    assert saved_token(cache_dir)['signInRegion'] == 'us-west-2'


def test_login_keeps_existing_session_when_overwrite_declined(
    run_login, fetch_token, write_config, config_path, cache_dir, no_tty
):
    original = f'[profile mine]\nregion = us-west-2\nlogin_session = {OTHER_SESSION_ARN}\n'
    write_config(original)

    with mock.patch(PROMPT_INPUT, return_value='n'):
        run_login(profile='mine')

    assert config_path.read_text() == original
    assert list(cache_dir.iterdir()) == []


def test_login_with_same_session_does_not_ask_to_overwrite(
    run_login, fetch_token, write_config, cache_dir, no_tty
):
    write_config(
        f'[profile mine]\nregion = us-west-2\nlogin_session = {SESSION_ARN}\n'
    )

    with mock.patch(PROMPT_INPUT) as prompt:
        run_login(profile='mine')

    prompt.assert_not_called()
    assert 'refreshToken' in saved_token(cache_dir)


def test_login_without_login_session_in_profile_does_not_ask_to_overwrite(
    run_login, fetch_token, write_config, config_path, no_tty
):
    write_config('[profile mine]\nregion = us-west-2\n')

    with mock.patch(PROMPT_INPUT) as prompt:
        run_login(profile='mine')

    prompt.assert_not_called()
    assert f'login_session = {SESSION_ARN}' in config_path.read_text()


class TestSignInRegion:
    def test_saved_when_no_endpoint_override(
        self, run_login, fetch_token, cache_dir, no_tty
    ):
        run_login(region='eu-central-1')

        assert saved_token(cache_dir)['signInRegion'] == 'eu-central-1'

    def test_omitted_with_endpoint_url_argument(
        self, run_login, fetch_token, cache_dir, no_tty
    ):
        run_login(endpoint_url='https://signin.example.com')

        assert 'signInRegion' not in saved_token(cache_dir)

    def test_omitted_with_endpoint_url_environment_variable(
        self, run_login, fetch_token, cache_dir, no_tty, monkeypatch
    ):
        monkeypatch.setenv('AWS_ENDPOINT_URL_SIGNIN', 'https://signin.test')

        run_login()

        assert 'signInRegion' not in saved_token(cache_dir)

    def test_omitted_with_endpoint_url_in_config_file(
        self, run_login, fetch_token, cache_dir, no_tty, write_config
    ):
        write_config(
            '[profile mine]\nservices = custom\n'
            '[services custom]\nsignin =\n  endpoint_url = https://s.test\n'
        )

        run_login(profile='mine')

        assert 'signInRegion' not in saved_token(cache_dir)

    def test_saved_when_configured_endpoints_are_ignored(
        self, run_login, fetch_token, cache_dir, no_tty, monkeypatch
    ):
        monkeypatch.setenv('AWS_ENDPOINT_URL_SIGNIN', 'https://signin.test')
        monkeypatch.setenv('AWS_IGNORE_CONFIGURED_ENDPOINT_URLS', 'true')

        run_login(region='us-west-2')

        assert saved_token(cache_dir)['signInRegion'] == 'us-west-2'


class TestRegionResolution:
    def test_prompt_is_used_when_profile_has_no_region(
        self, run_login, fetch_token, write_config, config_path, no_tty
    ):
        write_config('[profile mine]\noutput = json\n')

        with mock.patch(REGION_PROMPT, return_value='eu-west-3'):
            run_login(profile='mine', region=None)

        assert 'region = eu-west-3' in config_path.read_text()

    def test_region_from_profile_is_used_without_prompting(
        self, run_login, fetch_token, write_config, cache_dir, no_tty
    ):
        write_config('[profile mine]\nregion = ap-south-1\n')

        with mock.patch(REGION_PROMPT) as region_prompt:
            run_login(profile='mine', region=None)

        region_prompt.assert_not_called()
        assert saved_token(cache_dir)['signInRegion'] == 'ap-south-1'

    def test_prompted_region_is_used_and_saved_to_profile(
        self, run_login, fetch_token, cache_dir, config_path, no_tty, capsys
    ):
        with mock.patch(REGION_PROMPT, return_value='eu-west-2'):
            run_login(profile='mine', region=None)

        assert saved_token(cache_dir)['signInRegion'] == 'eu-west-2'
        assert config_path.read_text() == (
            f'[profile mine]\nlogin_session = {SESSION_ARN}\n'
            'region = eu-west-2\n'
        )
        assert 'No AWS region has been configured.' in capsys.readouterr().out

    def test_prompt_defaults_to_us_east_1_when_answer_is_empty(
        self, run_login, fetch_token, config_path, no_tty
    ):
        with mock.patch(REGION_PROMPT, return_value=''):
            run_login(profile='mine', region=None)

        assert 'region = us-east-1' in config_path.read_text()

    def test_prompt_is_used_when_profile_does_not_exist(
        self, run_login, fetch_token, config_path, no_tty
    ):
        # The profile can't be read until it exists, so there's no region
        with mock.patch(REGION_PROMPT, return_value='sa-east-1') as prompt:
            run_login(profile='brand-new', region=None)

        assert prompt.call_args[0][:2] == ('us-east-1', 'AWS Region')
        assert '[profile brand-new]' in config_path.read_text()

    def test_prompted_region_replaced_by_home_region_when_confirmed(
        self, run_login, fetch_token, cache_dir, config_path, tty
    ):
        fetch_token.same_device.return_value = (
            make_access_token(home_region='eu-north-1'),
            SESSION_ARN,
        )

        with mock.patch(REGION_PROMPT, return_value='us-west-2'):
            with mock.patch(PROMPT_INPUT, return_value='y'):
                run_login(profile='mine', region=None)

        assert 'region = eu-north-1' in config_path.read_text()
        assert saved_token(cache_dir)['signInRegion'] == 'us-west-2'

    def test_prompted_region_kept_when_home_region_declined(
        self, run_login, fetch_token, config_path, tty
    ):
        fetch_token.same_device.return_value = (
            make_access_token(home_region='eu-north-1'),
            SESSION_ARN,
        )

        with mock.patch(REGION_PROMPT, return_value='us-west-2'):
            with mock.patch(PROMPT_INPUT, return_value='n'):
                run_login(profile='mine', region=None)

        assert 'region = us-west-2' in config_path.read_text()


class TestProfileRegion:
    @pytest.fixture
    def home_region_token(self, fetch_token):
        fetch_token.same_device.return_value = (
            make_access_token(home_region='eu-north-1'),
            SESSION_ARN,
        )

    def test_existing_profile_region_replaced_by_home_region_when_confirmed(
        self,
        run_login,
        home_region_token,
        write_config,
        config_path,
        tty,
        capsys,
    ):
        write_config('[profile mine]\nregion = us-west-2\n')

        with mock.patch(PROMPT_INPUT, return_value='y') as prompt:
            run_login(profile='mine')

        assert (
            'configured for region us-west-2, but the home region'
            in prompt.call_args[0][0]
        )
        assert config_path.read_text() == (
            f'[profile mine]\nregion = eu-north-1\nlogin_session = {SESSION_ARN}\n'
        )
        assert 'Set region to eu-north-1' in capsys.readouterr().out

    @pytest.mark.parametrize('answer', ['n', KeyboardInterrupt, EOFError])
    def test_existing_profile_region_kept_when_home_region_not_accepted(
        self,
        run_login,
        home_region_token,
        write_config,
        config_path,
        tty,
        answer,
    ):
        write_config('[profile mine]\nregion = us-west-2\n')
        kwargs = (
            {'return_value': answer}
            if isinstance(answer, str)
            else {'side_effect': answer}
        )

        with mock.patch(PROMPT_INPUT, **kwargs):
            run_login(profile='mine')

        assert config_path.read_text() == (
            f'[profile mine]\nregion = us-west-2\nlogin_session = {SESSION_ARN}\n'
        )

    def test_existing_profile_region_kept_without_a_terminal(
        self,
        run_login,
        home_region_token,
        write_config,
        config_path,
        no_tty,
    ):
        write_config('[profile mine]\nregion = us-west-2\n')

        with mock.patch(PROMPT_INPUT) as prompt:
            run_login(profile='mine')

        prompt.assert_not_called()
        assert 'region = us-west-2' in config_path.read_text()

    def test_existing_profile_region_kept_when_it_is_the_home_region(
        self,
        run_login,
        home_region_token,
        write_config,
        config_path,
        tty,
        capsys,
    ):
        write_config('[profile mine]\nregion = eu-north-1\n')

        with mock.patch(PROMPT_INPUT) as prompt:
            run_login(profile='mine')

        prompt.assert_not_called()
        assert config_path.read_text() == (
            f'[profile mine]\nregion = eu-north-1\nlogin_session = {SESSION_ARN}\n'
        )
        assert 'Set region to' not in capsys.readouterr().out

    def test_existing_profile_region_kept_when_account_has_no_home_region(
        self, run_login, fetch_token, write_config, config_path, tty, capsys
    ):
        write_config('[profile mine]\nregion = us-west-2\n')

        with mock.patch(PROMPT_INPUT) as prompt:
            run_login(profile='mine')

        prompt.assert_not_called()
        assert config_path.read_text() == (
            f'[profile mine]\nregion = us-west-2\nlogin_session = {SESSION_ARN}\n'
        )
        assert 'Set region to' not in capsys.readouterr().out

    def test_region_option_is_not_saved_without_a_terminal(
        self, run_login, fetch_token, config_path, no_tty
    ):
        with mock.patch(REGION_PROMPT) as region_prompt:
            run_login(profile='mine', region='us-west-2')

        region_prompt.assert_not_called()
        assert 'region' not in config_path.read_text()

    def test_profile_region_prompt_defaults_to_home_region(
        self, run_login, home_region_token, config_path, tty, capsys
    ):
        with mock.patch(REGION_PROMPT, return_value='eu-north-1') as prompt:
            run_login(profile='mine', region='us-west-2')

        assert prompt.call_args[0][0] == 'eu-north-1'
        assert 'region = eu-north-1' in config_path.read_text()
        assert 'No region is set for profile mine.' in capsys.readouterr().out

    def test_profile_region_prompt_defaults_to_sign_in_region(
        self, run_login, fetch_token, config_path, tty
    ):
        with mock.patch(REGION_PROMPT, return_value='') as prompt:
            run_login(profile='mine', region='us-west-2')

        assert prompt.call_args[0][0] == 'us-west-2'
        assert 'region = us-west-2' in config_path.read_text()

    def test_profile_region_prompt_answer_is_saved(
        self, run_login, fetch_token, config_path, tty
    ):
        with mock.patch(REGION_PROMPT, return_value='ap-southeast-2'):
            run_login(profile='mine', region='us-west-2')

        assert 'region = ap-southeast-2' in config_path.read_text()

    @pytest.mark.parametrize('error', [KeyboardInterrupt, EOFError])
    def test_login_succeeds_without_region_when_profile_prompt_aborted(
        self, run_login, fetch_token, config_path, cache_dir, tty, error
    ):
        with mock.patch(REGION_PROMPT, side_effect=error):
            run_login(profile='mine', region='us-west-2')

        assert config_path.read_text() == (
            f'[profile mine]\nlogin_session = {SESSION_ARN}\n'
        )
        assert saved_token(cache_dir)['signInRegion'] == 'us-west-2'


def test_login_defaults_to_cache_directory_and_config_file_from_environment(
    make_session, fetch_token, aws_dir, config_path, no_tty, monkeypatch
):
    cache_dir = aws_dir / 'env-cache'
    monkeypatch.setenv('AWS_LOGIN_CACHE_DIRECTORY', str(cache_dir))
    command = LoginCommand(make_session('mine'))

    command._run_main(
        Namespace(remote=False, redirect_port=None),
        Namespace(region='us-west-2', endpoint_url=None, verify_ssl=None),
    )

    assert saved_token(cache_dir)['signInRegion'] == 'us-west-2'
    assert config_path.read_text() == (
        f'[profile mine]\nlogin_session = {SESSION_ARN}\n'
    )


def test_register_login_cmds_adds_login_logout_and_signup_commands(
    make_session,
):
    emitter = HierarchicalEmitter()
    register_login_cmds(emitter)
    command_table = {}

    emitter.emit(
        'building-command-table.main',
        command_table=command_table,
        session=make_session(),
    )

    assert {name: type(cmd) for name, cmd in command_table.items()} == {
        'login': LoginCommand,
        'logout': LogoutCommand,
        'signup': SignupCommand,
    }


def test_login_writes_profile_through_the_given_config_file_writer(
    make_session, fetch_token, cache_dir, config_path, no_tty
):
    writer = mock.Mock()
    command = LoginCommand(
        make_session('mine'),
        LoginCredentialsLoader(JSONFileCache(str(cache_dir))),
        config_file_writer=writer,
    )

    command._run_main(
        Namespace(remote=False, redirect_port=None),
        Namespace(region='us-west-2', endpoint_url=None, verify_ssl=None),
    )

    writer.update_config.assert_called_once_with(
        {'__section__': 'profile mine', 'login_session': SESSION_ARN},
        str(config_path),
    )
    assert not config_path.exists()
