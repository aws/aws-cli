# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
from argparse import Namespace
from unittest import mock

import pytest
from botocore.session import Session

from awscli.clidriver import create_clidriver
from awscli.customizations.login.login import LoginCommand
from awscli.customizations.sso.login import LoginCommand as SSOLoginCommand

GLOBAL_ARGS = Namespace(region='us-east-1', endpoint_url=None, verify_ssl=None)
ARN = 'arn:aws:iam::0123456789012:user/Admin'


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    for name in (
        'AWS_PROFILE',
        'AWS_DEFAULT_PROFILE',
        'AWS_ACCESS_KEY_ID',
        'AWS_SECRET_ACCESS_KEY',
        'AWS_SESSION_TOKEN',
        'AWS_REGION',
        'AWS_DEFAULT_REGION',
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    config = tmp_path / 'config'
    credentials = tmp_path / 'credentials'
    config.write_text('')
    credentials.write_text('')
    monkeypatch.setenv('AWS_CONFIG_FILE', str(config))
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(credentials))
    return config


def run(*args):
    driver = create_clidriver()
    with mock.patch('sys.stdout'), mock.patch('sys.stderr'):
        return driver.main(list(args))


# Each row is the file before, the profile, and the file after.
CONFIGURE_SET = [
    pytest.param(
        '[profile "my p"]\nregion = us-east-1\n',
        'my p',
        '[profile "my p"]\nregion = us-west-2\n',
        id='double-quoted header',
    ),
    pytest.param(
        "[profile 'my p']\nregion = us-east-1\n",
        'my p',
        "[profile 'my p']\nregion = us-west-2\n",
        id='single-quoted header',
    ),
    pytest.param(
        '[profile  ci]\nregion = us-east-1\n',
        'ci',
        '[profile  ci]\nregion = us-west-2\n',
        id='header with two spaces',
    ),
    pytest.param(
        '[profile default]\nregion = us-east-1\n',
        'default',
        '[profile default]\nregion = us-east-1\n[default]\nregion = us-west-2\n',
        id='profile default gets a new default section',
    ),
    pytest.param(
        '[profile ci]\nregion = us-east-1\n[profile  ci]\nregion = us-east-2\n',
        'ci',
        '[profile ci]\nregion = us-east-1\n[profile  ci]\nregion = us-west-2\n',
        id='profile in two sections: the last one is updated',
    ),
]


@pytest.mark.parametrize('before, profile, after', CONFIGURE_SET)
def test_configure_set_writes_section(config_file, before, profile, after):
    config_file.write_text(before)
    assert (
        run('configure', 'set', 'region', 'us-west-2', '--profile', profile)
        == 0
    )
    assert config_file.read_text() == after


def test_configure_set_sso_session_double_quoted(config_file):
    config_file.write_text('[sso-session "my s"]\nsso_region = us-east-1\n')
    run('configure', 'set', 'sso_region', 'us-west-2', '--sso-session', 'my s')
    assert config_file.read_text() == (
        '[sso-session "my s"]\nsso_region = us-west-2\n'
    )


# aws configure get reads the same headers the way botocore does.
CONFIGURE_GET = [
    pytest.param(
        '[profile "my p"]\nregion = us-west-2\n', 'my p', id='quoted'
    ),
    pytest.param('[profile  ci]\nregion = us-west-2\n', 'ci', id='two spaces'),
    pytest.param(
        '[profile default]\nregion = us-west-2\n',
        'default',
        id='profile default',
    ),
    pytest.param(
        '[profile ci]\nregion = us-east-1\n[profile  ci]\nregion = us-west-2\n',
        'ci',
        id='two sections: the last wins',
    ),
]


@pytest.mark.parametrize('before, profile', CONFIGURE_GET)
def test_configure_get_reads_section(config_file, capsys, before, profile):
    config_file.write_text(before)
    driver = create_clidriver()
    assert (
        driver.main(['configure', 'get', 'region', '--profile', profile]) == 0
    )
    assert capsys.readouterr().out.strip() == 'us-west-2'


LOGIN = [
    pytest.param(
        '[profile "my p"]\nregion = us-east-1\n',
        'my p',
        '[profile "my p"]\nregion = us-east-1\nlogin_session = {arn}\n',
        id='double-quoted header',
    ),
    pytest.param(
        '[profile  ci]\nregion = us-east-1\n',
        'ci',
        '[profile  ci]\nregion = us-east-1\nlogin_session = {arn}\n',
        id='header with two spaces',
    ),
    pytest.param(
        '[profile default]\nregion = us-east-1\n',
        'default',
        '[profile default]\nregion = us-east-1\n'
        '[default]\nlogin_session = {arn}\n',
        id='profile default gets a new default section',
    ),
]


@pytest.mark.parametrize('before, profile, after', LOGIN)
@mock.patch('awscli.customizations.login.login.AuthCodeFetcher')
@mock.patch('awscli.customizations.login.utils.get_base_sign_in_uri')
@mock.patch(
    'awscli.customizations.login.utils.SameDeviceLoginTokenFetcher.fetch_token'
)
@mock.patch(
    'awscli.customizations.login.login.is_stdin_a_tty', return_value=False
)
def test_login_writes_login_session(
    _tty, fetch_token, base_uri, _fetcher, config_file, before, profile, after
):
    config_file.write_text(before)
    base_uri.return_value = 'https://foo'
    fetch_token.return_value = (
        {'accessToken': 'a', 'idToken': 'x.e30.y', 'expiresIn': 3600},
        ARN,
    )
    command = LoginCommand(Session(profile=profile), token_loader=mock.Mock())
    with mock.patch('sys.stdout'), mock.patch('sys.stderr'):
        command([], GLOBAL_ARGS)
    assert config_file.read_text() == after.format(arn=ARN)


# aws sso login rewrites sso_region after a start URL redirect.
SSO_REGION = [
    pytest.param(
        '[sso-session "my s"]\nsso_region = us-east-1\n',
        {'session_name': 'my s'},
        None,
        '[sso-session "my s"]\nsso_region = us-west-2\n',
        id='double-quoted session',
    ),
    pytest.param(
        "[sso-session 'my s']\nsso_region = us-east-1\n",
        {'session_name': 'my s'},
        None,
        "[sso-session 'my s']\nsso_region = us-east-1\n"
        '[sso-session my s]\nsso_region = us-west-2\n',
        id='single-quoted session gets a section the CLI cannot read',
    ),
    pytest.param(
        '[profile  ci]\nsso_region = us-east-1\n',
        {},
        'ci',
        '[profile  ci]\nsso_region = us-west-2\n',
        id='legacy profile header with two spaces',
    ),
]


@pytest.mark.parametrize('before, sso_config, profile, after', SSO_REGION)
def test_sso_login_region_rewrite(
    config_file, before, sso_config, profile, after
):
    config_file.write_text(before)
    command = SSOLoginCommand(Session(profile=profile))
    command._write_sso_region(sso_config, 'us-west-2')
    assert config_file.read_text() == after
